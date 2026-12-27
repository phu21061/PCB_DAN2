param(
	[ValidateSet('collect', 'inference', 'inference-diag')]
	[string]$Mode = 'collect'
)

$ErrorActionPreference = 'Stop'

foreach ($tool in @('cmake', 'ninja', 'python')) {
	if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
		throw "$tool was not found. Open an nRF Connect SDK v3.4.3 toolchain terminal first."
	}
}

$sourceRoot = $PSScriptRoot
$modeConfig = Join-Path $sourceRoot "overlay-$Mode.conf"
if (-not (Test-Path -LiteralPath $modeConfig)) {
	throw "Build mode configuration was not found: $modeConfig"
}
$sdkRoot = if ($env:ZEPHYR_BASE) {
	Split-Path -Path $env:ZEPHYR_BASE -Parent
} else {
	'C:\ncs\v3.4.3'
}
if (-not (Test-Path -LiteralPath (Join-Path $sdkRoot '.west'))) {
	throw "NCS workspace not found at $sdkRoot. Set ZEPHYR_BASE or update the v3.4.3 SDK path."
}

$tempParent = [System.IO.Path]::GetTempPath().TrimEnd('\')
if ($tempParent -match '\s') {
	throw "NCS Kconfig cannot use this Windows path because it contains spaces: $tempParent. Set TEMP to a writable path without spaces and rerun."
}

$stageRoot = Join-Path $tempParent ("wc_stage_" + $Mode)
$appPath = Join-Path $stageRoot 'bringup'
if (Test-Path -LiteralPath $stageRoot) {
	Remove-Item -LiteralPath $stageRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $appPath -Force | Out-Null

Get-ChildItem -LiteralPath $sourceRoot -Force |
	Where-Object { $_.Name -notin @('build', 'artifacts') } |
	Copy-Item -Destination $appPath -Recurse -Force

$board = 'watch_clock/nrf54l15/cpuapp'
$buildDir = Join-Path $appPath 'build'
Write-Host "Building $board from staged source: $appPath"
$moduleRoots = @(
	(Join-Path $sdkRoot 'nrf'),
	(Join-Path $sdkRoot 'nrfxlib'),
	(Join-Path $sdkRoot 'bootloader\mcuboot')
)
$moduleFiles = Get-ChildItem -LiteralPath (Join-Path $sdkRoot 'modules') -Filter 'module.yml' -Recurse |
	Where-Object {
		$_.FullName -match '\\zephyr\\module\.yml$' -and
		$_.FullName -notmatch '\\(test|tests|third_party|config)\\'
	}
$optionalModulesRoot = Join-Path $sdkRoot 'optional\modules'
if (Test-Path -LiteralPath $optionalModulesRoot) {
	$moduleFiles += Get-ChildItem -LiteralPath $optionalModulesRoot -Filter 'module.yml' -Recurse |
		Where-Object {
			$_.FullName -match '\\zephyr\\module\.yml$' -and
			$_.FullName -notmatch '\\(test|tests|third_party|config)\\'
		}
}
$moduleRoots += $moduleFiles | ForEach-Object { Split-Path -Path $_.Directory.FullName -Parent }
$moduleRoots = @($moduleRoots | Sort-Object -Unique)
foreach ($moduleRoot in $moduleRoots) {
	if (-not (Test-Path -LiteralPath (Join-Path $moduleRoot 'zephyr\module.yml'))) {
		throw "Expected Zephyr module metadata was not found: $moduleRoot"
	}
}

# SDK Manager installations are archive-based and may not have west's manifest-rev
# metadata. Explicit module roots let Zephyr configure from that installed source tree.
$westStub = Join-Path $stageRoot 'python-no-west\west'
New-Item -ItemType Directory -Path $westStub -Force | Out-Null
[System.IO.File]::WriteAllText(
	(Join-Path $westStub '__init__.py'),
	'raise ImportError("west manifest metadata is unavailable in this SDK archive")'
)
$previousPythonPath = $env:PYTHONPATH
$previousUserCache = $env:USER_CACHE_DIR
$previousCapabilityCache = $env:ZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR
$previousCcacheDisable = $env:CCACHE_DISABLE
$previousCcacheDir = $env:CCACHE_DIR
$previousGitConfigCount = $env:GIT_CONFIG_COUNT
$previousGitConfigKey0 = $env:GIT_CONFIG_KEY_0
$previousGitConfigValue0 = $env:GIT_CONFIG_VALUE_0
$previousGitConfigKey1 = $env:GIT_CONFIG_KEY_1
$previousGitConfigValue1 = $env:GIT_CONFIG_VALUE_1
$env:PYTHONPATH = if ($previousPythonPath) { "$stageRoot\python-no-west;$previousPythonPath" } else { "$stageRoot\python-no-west" }
$env:USER_CACHE_DIR = (Join-Path $tempParent 'wc_zephyr_cache').Replace('\', '/')
$env:ZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR = "$($env:USER_CACHE_DIR)/ToolchainCapabilityDatabase"
New-Item -ItemType Directory -Path $env:ZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR -Force | Out-Null
$env:CCACHE_DISABLE = '1'
$env:CCACHE_DIR = Join-Path $stageRoot 'ccache'
$env:GIT_CONFIG_COUNT = '2'
$env:GIT_CONFIG_KEY_0 = 'safe.directory'
$env:GIT_CONFIG_VALUE_0 = (Join-Path $sdkRoot 'nrf').Replace('\', '/')
$env:GIT_CONFIG_KEY_1 = 'safe.directory'
$env:GIT_CONFIG_VALUE_1 = (Join-Path $sdkRoot 'zephyr').Replace('\', '/')
$moduleList = $moduleRoots -join ';'
$cmakeArgs = @(
	'-S', $appPath,
	'-B', $buildDir,
	'-GNinja',
	"-DBOARD=$board",
	"-DBOARD_ROOT=$appPath",
	"-DZEPHYR_MODULES=$moduleList",
	"-DEXTRA_CONF_FILE=$(Join-Path $appPath "overlay-$Mode.conf")",
	"-DUSER_CACHE_DIR=$env:USER_CACHE_DIR",
	"-DZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR=$env:ZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR"
)
if (-not $env:ZEPHYR_BASE) {
	$env:ZEPHYR_BASE = Join-Path $sdkRoot 'zephyr'
}
if (-not $env:ZEPHYR_SDK_INSTALL_DIR) {
	throw 'ZEPHYR_SDK_INSTALL_DIR is not set. Open an nRF Connect SDK toolchain terminal.'
}
if (-not $env:ZEPHYR_TOOLCHAIN_VARIANT) {
	$env:ZEPHYR_TOOLCHAIN_VARIANT = 'zephyr'
}
Push-Location $sdkRoot
try {
	& cmake @cmakeArgs
	$buildExit = $LASTEXITCODE
	if ($buildExit -eq 0) {
		& cmake --build $buildDir --parallel 8
		$buildExit = $LASTEXITCODE
	}
} finally {
	Pop-Location
	$env:PYTHONPATH = $previousPythonPath
	$env:USER_CACHE_DIR = $previousUserCache
	$env:ZEPHYR_TOOLCHAIN_CAPABILITY_CACHE_DIR = $previousCapabilityCache
	$env:CCACHE_DISABLE = $previousCcacheDisable
	$env:CCACHE_DIR = $previousCcacheDir
	$env:GIT_CONFIG_COUNT = $previousGitConfigCount
	$env:GIT_CONFIG_KEY_0 = $previousGitConfigKey0
	$env:GIT_CONFIG_VALUE_0 = $previousGitConfigValue0
	$env:GIT_CONFIG_KEY_1 = $previousGitConfigKey1
	$env:GIT_CONFIG_VALUE_1 = $previousGitConfigValue1
}
if ($buildExit -ne 0) {
	exit $buildExit
}

$zephyrOutput = Join-Path $buildDir 'zephyr'
$artifactOutput = Join-Path $sourceRoot 'artifacts'
foreach ($file in @('zephyr.hex', 'zephyr.elf', 'zephyr.bin')) {
	$builtFile = Join-Path $zephyrOutput $file
	if (-not (Test-Path -LiteralPath $builtFile)) {
		throw "Build succeeded but expected output was missing: $builtFile"
	}
	New-Item -ItemType Directory -Path $artifactOutput -Force | Out-Null
	Copy-Item -LiteralPath $builtFile -Destination $artifactOutput -Force
}

Write-Host 'BUILD PASS (compile/link only; no hardware was tested).'
Get-ChildItem -LiteralPath $artifactOutput | Select-Object Name, Length
