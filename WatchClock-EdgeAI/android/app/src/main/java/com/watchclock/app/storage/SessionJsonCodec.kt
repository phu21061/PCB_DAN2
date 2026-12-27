package com.watchclock.app.storage

/**
 * Pure Kotlin RFC-8259 JSON serializer (and minimal parser for recovery) so both
 * Android runtime and JVM unit tests produce identical JSON without org.json stubs.
 */
object SessionJsonCodec {

    fun toJson(value: Any?, indent: Int = 2): String {
        val sb = StringBuilder()
        writeValue(sb, value, indent, 0)
        return sb.toString()
    }

    private fun writeValue(sb: StringBuilder, value: Any?, indent: Int, depth: Int) {
        when (value) {
            null -> sb.append("null")
            is Boolean -> sb.append(if (value) "true" else "false")
            is Byte, is Short, is Int, is Long, is ULong -> sb.append(value.toString())
            is Float, is Double -> {
                val d = (value as Number).toDouble()
                sb.append(if (d.isFinite()) d.toString() else "null")
            }

            is String -> writeQuoted(sb, value)
            is Map<*, *> -> writeObject(sb, value, indent, depth)
            is Iterable<*> -> writeArray(sb, value, indent, depth)
            else -> writeQuoted(sb, value.toString())
        }
    }

    private fun writeQuoted(sb: StringBuilder, text: String) {
        sb.append('"')
        for (ch in text) {
            when (ch) {
                '"' -> sb.append("\\\"")
                '\\' -> sb.append("\\\\")
                '\b' -> sb.append("\\b")
                '\u000C' -> sb.append("\\f")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> if (ch.code < 0x20) {
                    sb.append(String.format("\\u%04x", ch.code))
                } else {
                    sb.append(ch)
                }
            }
        }
        sb.append('"')
    }

    private fun writeObject(sb: StringBuilder, map: Map<*, *>, indent: Int, depth: Int) {
        if (map.isEmpty()) {
            sb.append("{}")
            return
        }
        sb.append('{')
        var first = true
        for ((k, v) in map) {
            if (!first) sb.append(',')
            first = false
            sb.append('\n').append(" ".repeat((depth + 1) * indent))
            writeQuoted(sb, k.toString())
            sb.append(": ")
            writeValue(sb, v, indent, depth + 1)
        }
        sb.append('\n').append(" ".repeat(depth * indent)).append('}')
    }

    private fun writeArray(sb: StringBuilder, items: Iterable<*>, indent: Int, depth: Int) {
        val list = items.toList()
        if (list.isEmpty()) {
            sb.append("[]")
            return
        }
        sb.append('[')
        list.forEachIndexed { idx, item ->
            if (idx > 0) sb.append(',')
            sb.append('\n').append(" ".repeat((depth + 1) * indent))
            writeValue(sb, item, indent, depth + 1)
        }
        sb.append('\n').append(" ".repeat(depth * indent)).append(']')
    }

    fun parseObject(json: String): Map<String, Any?> {
        val parser = Parser(json)
        parser.skipWs()
        val res = parser.readObject()
        parser.skipWs()
        return res
    }

    private class Parser(private val src: String) {
        private var pos = 0

        fun skipWs() {
            while (pos < src.length && src[pos].isWhitespace()) pos++
        }

        private fun readValue(): Any? {
            skipWs()
            if (pos >= src.length) throw IllegalArgumentException("Unexpected EOF")
            return when (val ch = src[pos]) {
                '{' -> readObject()
                '[' -> readArray()
                '"' -> readString()
                't' -> expectLiteral("true", true)
                'f' -> expectLiteral("false", false)
                'n' -> expectLiteral("null", null)
                '-', in '0'..'9' -> readNumber()
                else -> throw IllegalArgumentException("Unexpected char '$ch' at $pos")
            }
        }

        fun readObject(): Map<String, Any?> {
            expectChar('{')
            skipWs()
            val map = LinkedHashMap<String, Any?>()
            if (peek() == '}') {
                pos++
                return map
            }
            while (true) {
                skipWs()
                val key = readString()
                skipWs()
                expectChar(':')
                val v = readValue()
                map[key] = v
                skipWs()
                when (peek()) {
                    ',' -> pos++
                    '}' -> {
                        pos++
                        return map
                    }
                    else -> throw IllegalArgumentException("Expected ',' or '}' at $pos")
                }
            }
        }

        private fun readArray(): List<Any?> {
            expectChar('[')
            skipWs()
            val list = ArrayList<Any?>()
            if (peek() == ']') {
                pos++
                return list
            }
            while (true) {
                list.add(readValue())
                skipWs()
                when (peek()) {
                    ',' -> pos++
                    ']' -> {
                        pos++
                        return list
                    }
                    else -> throw IllegalArgumentException("Expected ',' or ']' at $pos")
                }
            }
        }

        private fun readString(): String {
            expectChar('"')
            val sb = StringBuilder()
            while (pos < src.length) {
                val ch = src[pos++]
                when (ch) {
                    '"' -> return sb.toString()
                    '\\' -> {
                        val esc = src[pos++]
                        when (esc) {
                            '"', '\\', '/' -> sb.append(esc)
                            'b' -> sb.append('\b')
                            'f' -> sb.append('\u000C')
                            'n' -> sb.append('\n')
                            'r' -> sb.append('\r')
                            't' -> sb.append('\t')
                            'u' -> {
                                val hex = src.substring(pos, pos + 4)
                                sb.append(hex.toInt(16).toChar())
                                pos += 4
                            }
                            else -> sb.append(esc)
                        }
                    }
                    else -> sb.append(ch)
                }
            }
            throw IllegalArgumentException("Unterminated string")
        }

        private fun readNumber(): Number {
            val start = pos
            while (pos < src.length && src[pos] in "-+0123456789.eE") pos++
            val token = src.substring(start, pos)
            return if (token.contains('.') || token.contains('e', true)) {
                token.toDouble()
            } else {
                token.toLong()
            }
        }

        private fun <T> expectLiteral(lit: String, value: T): T {
            if (!src.startsWith(lit, pos)) throw IllegalArgumentException("Expected $lit at $pos")
            pos += lit.length
            return value
        }

        private fun expectChar(ch: Char) {
            if (pos >= src.length || src[pos] != ch) {
                throw IllegalArgumentException("Expected '$ch' at $pos")
            }
            pos++
        }

        private fun peek(): Char? = if (pos < src.length) src[pos] else null
    }
}
