from pathlib import Path
import pcbnew as p,json,math,csv,hashlib,collections,xml.etree.ElementTree as ET,sys,re
R=Path(sys.argv[1]);D=R/'reports';b=p.LoadBoard(str(R/'watch_clock.kicad_pcb'));MM=p.FromMM

def forms(text,head):
 out=[]
 for m in re.finditer(r'\('+head+r'(?=\s)',text):
  start=m.start();depth=0;quoted=False;escape=False
  for i in range(start,len(text)):
   c=text[i]
   if escape:escape=False;continue
   if quoted and c=='\\':escape=True;continue
   if c=='"':quoted=not quoted;continue
   if not quoted:
    if c=='(':depth+=1
    elif c==')':
     depth-=1
     if depth==0:out.append(re.sub(r'\s+',' ',text[start:i+1]));break
 return sorted(out)
original=(R/'source_original/watch_clock_original.kicad_sch').read_text()
final=(R/'watch_clock.kicad_sch').read_text()
assert forms(original,'bus')==forms(final,'bus')
assert [v for v in forms(original,'label') if v.startswith('(label "MCU"')]==[v for v in forms(final,'label') if v.startswith('(label "MCU"')]
def user(v):return [round(p.ToMM(v.x)-100,6),round(140-p.ToMM(v.y),6)]
def erc(name):
 d=json.loads((D/name).read_text());rows=[v for s in d['sheets'] for v in s['violations']]
 for v in rows:
  if v['type']=='multiple_net_names':v['items']=[i['description'] for i in v['items']]
  # KiCad can select either segment of the same unchanged MCU bus junction.
  # All bus geometry/UUIDs and the MCU label were compared above.
  if v['type']=='bus_to_net_conflict':v['items']=[i for i in v['items'] if i['description'].startswith("Label 'MCU'")]
 return sorted(json.dumps(v,sort_keys=True) for v in rows),collections.Counter(v['severity'] for v in rows)
def nets(name):return {n.attrib['name']:{(a.attrib['ref'],a.attrib['pin']) for a in n} for n in ET.parse(D/name).getroot().find('nets')}
old=nets('input_netlist.xml');new=nets('final_netlist.xml');assert new['GND']-old['GND']=={('SW2','MP')};assert old=={n:v-{('SW2','MP')} for n,v in new.items()}
ei,ec=erc('input_erc.json');ef,fc=erc('final_erc.json');assert ei==ef
drc=json.loads((D/'final_drc.json').read_text());assert not drc['violations'] and not drc['unconnected_items'] and not drc['schematic_parity']
settings=b.GetDesignSettings();thickness=p.ToMM(settings.GetBoardThickness());assert abs(thickness-1)<1e-6
edges=[g for g in b.GetDrawings() if g.GetLayer()==p.Edge_Cuts];xs=[p.ToMM(v.x) for g in edges for v in [g.GetStart(),g.GetEnd()]];ys=[p.ToMM(v.y) for g in edges for v in [g.GetStart(),g.GetEnd()]];size=[max(xs)-min(xs),max(ys)-min(ys)];assert all(abs(a-c)<1e-6 for a,c in zip(size,[50,50]))
fps={f.GetReference():f for f in b.GetFootprints()};assert all(math.dist(user(fps[ref].GetPosition()),pt)<1e-6 for ref,pt in [('H1',[3.3,2.4]),('H2',[33.9,37.4])])
placements=[]
for f in b.GetFootprints():
 placements.append({'reference':f.GetReference(),'value':f.GetValue(),'x_mm':user(f.GetPosition())[0],'y_mm':user(f.GetPosition())[1],'rotation_deg':f.GetOrientationDegrees(),'side':'Top' if f.GetLayer()==p.F_Cu else 'Bottom','footprint':f.GetFPID().Format().wx_str() if False else str(f.GetFPID().GetLibNickname())+':'+str(f.GetFPID().GetLibItemName())})
placements.sort(key=lambda v:v['reference'])
with (R/'assembly/placement_top_coordinates.csv').open('w',newline='',encoding='utf-8-sig') as f:
 w=csv.DictWriter(f,fieldnames=list(placements[0]));w.writeheader();w.writerows(placements)
(D/'placement.json').write_text(json.dumps(placements,indent=2))
widths=collections.defaultdict(list);vias=collections.Counter();via_rows=[];gnd_escape=[]
for t in b.GetTracks():
 if isinstance(t,p.PCB_VIA):
  dia=p.ToMM(t.GetWidth(p.F_Cu));drill=p.ToMM(t.GetDrillValue());assert abs(dia-.65)<1e-6 and abs(drill-.3)<1e-6;vias[t.GetNetname()]+=1;via_rows.append((t.GetPosition(),t.GetNetname()))
 else:
  w=p.ToMM(t.GetWidth());widths[t.GetNetname()].append(w)
  if t.GetNetname()=='GND' and w<.499999:gnd_escape.append({'width_mm':w,'length_mm':p.ToMM(t.GetLength()),'start':user(t.GetStart()),'end':user(t.GetEnd()),'side':'Top' if t.GetLayer()==p.F_Cu else 'Bottom'})
  assert w>=.149999
  if t.GetNetname()=='+3.3V':assert w>=.399999
  if t.GetNetname() in ['B+','B-','/VCC']:assert w>=.499999
  if t.GetNetname()=='Net-(SW2-B)':assert w>=.199999
assert sum(vias[n] for n in ['DAT3','CMD','CLK','DAT0'])==4
pad9=next(a for a in fps['U3'].Pads() if a.GetNumber()=='9' and a.IsOnLayer(p.B_Cu));epvias=[user(v) for v,n in via_rows if n=='GND' and pad9.GetEffectiveShape(p.B_Cu).Collide(p.SHAPE_CIRCLE(v,1),0)];assert len(epvias)==4
# All non-mounting copper pads respect the full 2.3 mm screw-head disks.
for ref,c in [('H1',[3.3,2.4]),('H2',[33.9,37.4])]:
 circle=p.SHAPE_CIRCLE(fps[ref].GetPosition(),MM(2.3))
 for f in b.GetFootprints():
  if f.GetReference() in ['H1','H2']:continue
  for a in f.Pads():
   for l in [p.F_Cu,p.B_Cu]:
    if a.IsOnLayer(l):assert not a.GetEffectiveShape(l).Collide(circle,0),(ref,f.GetReference(),a.GetNumber())
slots=[]
for f in b.GetFootprints():
 for a in f.Pads():
  dd=a.GetDrillSize()
  if dd.x and dd.x!=dd.y:
   minimum=min(p.ToMM(dd.x),p.ToMM(dd.y));npth=a.GetAttribute()==p.PAD_ATTRIB_NPTH;assert minimum>=((.8 if npth else .5)-1e-6);slots.append({'reference':f.GetReference(),'pad':a.GetNumber(),'minor_mm':minimum,'major_mm':max(p.ToMM(dd.x),p.ToMM(dd.y)),'plated':not npth})
for f in b.GetFootprints():
 for m in f.Models():assert m.m_Filename.startswith('${KIPRJMOD}/') and (R/m.m_Filename[len('${KIPRJMOD}/'):]).is_file(),m.m_Filename
minimum_via_hole_gap=min(math.hypot(a.x-c.x,a.y-c.y)/1e6-.3 for i,(a,n) in enumerate(via_rows) for c,m in via_rows[:i]);assert minimum_via_hole_gap>=.299999
audit={'board_mm':size,'thickness_mm':thickness,'copper_layers':b.GetCopperLayerCount(),'footprints':len(fps),'tracks_and_vias':len(list(b.GetTracks())),'vias_by_net':dict(vias),'via_diameter_mm':.65,'via_drill_mm':.3,'minimum_via_to_via_hole_gap_mm':minimum_via_hole_gap,'SPI_signal_vias':4,'U3_EPAD_vias':epvias,'widths_mm':{n:sorted(set(round(v,6) for v in vv)) for n,vv in widths.items()},'GND_IC_escapes_below_0.5_mm':gnd_escape,'slots':slots,'DRC_violations':0,'unconnected_items':0,'schematic_parity_issues':0,'ERC_unchanged':True,'ERC_counts':dict(fc),'all_existing_net_nodes_preserved':True,'added_node':'SW2.MP -> GND','J1_SH_internal_connection_mode':fps['J1'].GetDuplicatePadNumbersAreJumpers(),'solder_mask_bridge_min_mm':p.ToMM(settings.m_SolderMaskMinWidth),'rules_exclusions':json.loads((R/'watch_clock.kicad_pro').read_text())['board']['design_settings']['drc_exclusions']}
(D/'board_audit.json').write_text(json.dumps(audit,indent=2));(D/'electrical_comparison.json').write_text(json.dumps({k:audit[k] for k in ['ERC_unchanged','ERC_counts','all_existing_net_nodes_preserved','added_node','J1_SH_internal_connection_mode']},indent=2))
print(json.dumps({k:audit[k] for k in ['board_mm','thickness_mm','footprints','tracks_and_vias','SPI_signal_vias','U3_EPAD_vias','ERC_counts']},indent=2));print('Low-current GND escapes',gnd_escape)

antenna=next(z for z in b.Zones() if z.GetZoneName()=='U4_ANTENNA_BOTH_LAYERS')
for t in b.GetTracks():
 for l in [p.F_Cu,p.B_Cu]:
  if t.IsOnLayer(l):assert not t.GetEffectiveShape(l).Collide(antenna.Outline(),0),t.GetNetname()
for f in b.GetFootprints():
 if f.GetReference()=='U4':continue
 for a in f.Pads():
  for l in [p.F_Cu,p.B_Cu]:
   if a.IsOnLayer(l):assert not a.GetEffectiveShape(l).Collide(antenna.Outline(),0),(f.GetReference(),a.GetNumber())
for z in b.Zones():
 if z.GetIsRuleArea():continue
 for l in [p.F_Cu,p.B_Cu]:
  if z.IsOnLayer(l):
   overlap=p.SHAPE_POLY_SET(z.GetFilledPolysList(l));overlap.BooleanIntersection(antenna.Outline())
   assert abs(overlap.Area())<1,z.GetZoneName()
vip=[]
for v in b.GetTracks():
 if not isinstance(v,p.PCB_VIA):continue
 hits=set()
 for f in b.GetFootprints():
  for a in f.Pads():
   if a.GetAttribute()!=p.PAD_ATTRIB_SMD or not any(a.IsOnLayer(l) for l in [p.F_Cu,p.B_Cu]):continue
   if a.GetEffectiveShape(a.GetLayer()).Collide(p.SHAPE_CIRCLE(v.GetPosition(),v.GetDrillValue()//2),0):hits.add((f.GetReference(),a.GetNumber()))
 if hits:
  assert all((ref=='U3' and pin=='9') or (ref=='J1' and v.GetNetname()=='/VCC') for ref,pin in hits),hits
  vip.append({'position_mm':user(v.GetPosition()),'net':v.GetNetname(),'pads':sorted(hits)})
assert len(vip)==6,len(vip)
(D/'via_in_pad.json').write_text(json.dumps(vip,indent=2))
audit.update({'antenna_keepout_mm':{'x':[2,22],'y':[45.84,53.9]},'antenna_copper_tracks_vias_pads_clear_both_layers':True,'intentional_via_in_pad_count':6,'incidental_via_in_pad_count':0})
(D/'board_audit.json').write_text(json.dumps(audit,indent=2));print('Antenna 4 mm exclusion verified; 6 intentional VIP, no incidental VIP')
