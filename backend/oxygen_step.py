"""Oxygen release from paired adsorbates, with a triplet gas reference."""
import json
import math
import re
import shlex
from pathlib import PurePosixPath

from paths import resolve_remote_path
from property_science import structure

# Only the server selects directories, from the authorized report and task map.
_READ = r"""
import json, re, sys, hashlib
from pathlib import Path
def read(folder, name, limit=32768):
    path = folder/name
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError(name)
    with path.open('rb') as f:
        f.seek(max(0,path.stat().st_size-limit))
        return f.read().decode('utf8','replace')
rows=[]
for root,sub in json.loads(sys.argv[1]):
    root=Path(root)
    if root.is_symlink(): raise ValueError('invalid path')
    opt=root/sub
    frac=root/'frac'
    out=read(opt,'OUTCAR',131072)
    vib=read(frac,'OUTCAR',131072)
    modes=re.findall(r'\d+ (f/i|f)\s*=.*?([\d.]+) cm-1\s+([\d.]+) meV',vib)
    if not modes or 'Elapsed time' not in vib or 'reached required accuracy' not in out or 'Elapsed time' not in out:
        raise ValueError('incomplete calculation')
    row=dict(energy=float(re.findall(r'TOTEN\s*=\s*([-\d.]+)',out)[-1]),
             final=read(opt,'CONTCAR'),initial=read(frac,'POSCAR'),modes=modes,
             tail_sha256=hashlib.sha256(vib.encode()).hexdigest())
    if not rows:
        row['spin']=float(re.findall(r'mag=\s*([-\d.]+)',read(opt,'OSZICAR'))[-1])
        row['mesh']=read(opt,'KPOINTS').splitlines()[3].strip()
        row['vectors']=vib.split('meV',1)[1].splitlines()[2:4]
        row['scf']=read(frac,'OUTCAR',2097152).count('aborting loop because EDIFF is reached')
    rows.append(row)
print(json.dumps(rows))
"""


def gas_correction(bond, quantum):
    # Ideal gas partition functions, linear rigid rotor and one harmonic stretch.
    h, k, ev = 6.62607015e-34, 1.380649e-23, 1.602176634e-19
    kt = k * 298.15
    mass = 31.998 * 1.66053906660e-27
    inertia = mass / 4 * (bond * 1e-10)**2
    trans = (2 * math.pi * mass * kt / h**2)**1.5 * kt / 1e5
    rot = 8 * math.pi**2 * inertia * kt / (2 * h**2)
    thermal = kt / ev
    return quantum/2 + thermal * (math.log1p(-math.exp(-quantum/thermal)) - math.log(trans * rot * 3))


def verify(row, expected):
    a, b = structure(row.pop('final')), structure(row.pop('initial'))
    if (a['atoms'] != b['atoms'] or a['lattice'] != b['lattice'] or
            any(math.dist(x,y) > 1e-5 for x,y in zip(a['fractional'], b['fractional']))):
        raise ValueError('优化末态与 frac/POSCAR 不对应')
    if expected is None or not math.isclose(row['energy'], expected, abs_tol=1e-6):
        raise ValueError('报告能量与远端 TOTEN 不符，请更新报告')
    row['imaginary'] = [float(cm) for kind,cm,_ in row['modes'] if kind == 'f/i']
    return a['composition']


def gas_reference(row, expected):
    if (verify(row,expected) != {'O':2} or abs(row['spin']-2) > .1
            or len(row['modes']) != 6 or row['scf'] < 13):
        raise ValueError('请核对 O₂ 组成、三重态及有限差分电子收敛')
    kind, cm, mev = row['modes'][0]
    a,b = [[float(x) for x in line.split()] for line in row.pop('vectors')]
    delta = [x-y for x,y in zip(a,b)]
    bond = math.hypot(*delta[:3])
    projection = abs(sum(x*y for x,y in zip(delta[:3],delta[3:]))) / (bond * math.sqrt(2))
    if kind != 'f' or projection < .95 or not 1 < bond < 1.5:
        raise ValueError('未确认 O₂ 键伸缩实频')
    correction = gas_correction(bond, float(mev)/1000)
    row.update(bond=bond, stretch=float(cm), correction=correction, free=expected+correction)
    return row


def comparison(doc, project, names):
    from automation.unknown import remote
    science = doc['science']
    gases = [o for o in science['opt'] if re.fullmatch('O[2₂]',o['task_name'],re.I)]
    paths = [p for p in science['free_energy'] if p['group_name'] in names]
    if len(gases)!=1 or not paths or len(paths)!=len(names) or any(len(p['structures'])!=2 for p in paths):
        raise ValueError('需要唯一的 O₂ 优化及选定的双态自由能路径')
    tasks = {t['task_id']:t for t in project['tasks']}
    outputs = {t['task_id']:t.get('latest_output_dir') for g in doc['tasks']['groups'] for t in g['tasks']}
    states = [s for path in paths for s in path['structures']]
    dirs = []
    for tid in [gases[0]['task_id']] + [s['opt_task_id'] for s in states]:
        task = tasks[tid]
        folder = task['remote_dir']
        sub = outputs.get(tid) or ''
        if (task['task_type']!='opt' or '..' in PurePosixPath(folder).parts
                or not re.fullmatch(r'(con\d+)?',sub)):
            raise ValueError('无法确定优化任务输出目录')
        dirs.append([resolve_remote_path(project['server'],folder),sub])
    try:
        rows=json.loads(remote(project['server'], "python3 - "+shlex.quote(json.dumps(dirs))+" <<'PYREAD'\n"+_READ+"\nPYREAD"))
    except (ValueError, OSError):
        raise ValueError('无法读取完整的优化与 frac 输出，请核对连接、目录和计算结束标记') from None
    gas = gas_reference(rows[0],gases[0]['final_energy_ev'])
    gas.update(task_id=gases[0]['task_id'],force=gases[0]['force_max_ev_per_a'])
    results=[]
    for i,path in enumerate(paths):
        pair=[]
        for j,s in enumerate(path['structures']):
            idx=1+2*i+j
            data=rows[idx]
            data['composition']=verify(data,s['dft_energy_ev'])
            if not s['corrected'] or not math.isfinite(s['correction_ev']):
                raise ValueError(path['group_name']+' 缺少吸附态修正')
            frac=tasks[s['frac_task_id']]
            if (frac.get('correction_temp') not in (None,298.15) or frac.get('correction')!=s['correction_ev']
                    or frac['remote_dir']!=tasks[s['opt_task_id']]['remote_dir']+'/frac'):
                raise ValueError(path['group_name']+' 请核实校正温度、数值和目录')
            data.update(temperature=frac.get('correction_temp'),folder=PurePosixPath(tasks[s['opt_task_id']]['remote_dir']).name,opt=s['opt_task_id'],frac=s['frac_task_id'],sub=dirs[idx][1],
                        correction=s['correction_ev'],free=data['energy']+s['correction_ev'])
            pair.append(data)
        a,b=pair
        composition=b['composition'].copy()
        composition['O']=composition.get('O',0)+1
        if a['composition']!=composition:
            raise ValueError(path['group_name']+' 两态组成变化并非仅移除一个 O')
        results.append(dict(label=path['group_name'],states=pair,
                            value_ev=b['free']-a['free']+gas['free']/2))
    return dict(type='calculation',property_id='oxygen.release',version='1',title='脱氧反应自由能对比',
                formula='ΔG = G(末态) + ½ G(O₂) − G(初态)',gas=gas,results=results,
                snapshot=doc['metadata']['generated_at'])


def markdown(card):
    gas=card['gas']
    rows=card['results']
    nitrate=all('no3rr' in r['label'].lower() for r in rows)
    step='*NO₃ → *NO₂ + ½O₂(g)' if nitrate else '初态 → 末态 + ½O₂(g)'
    parts=[f"**{step}**　{card['formula']}",
           f"298.15 K · 1 bar　G(O₂) = {gas['energy']:.8f} + ({gas['correction']:+.6f}) = **{gas['free']:.6f} eV**，每步计入 {gas['free']/2:+.6f} eV。",
           ' | '.join(['模型','G 初态 (eV)','G 末态 (eV)','原差值 (eV)','配平 ΔG (eV)'])+'\n---|---:|---:|---:|---:']
    for row in rows:
        a,b=row['states']
        parts[-1]+=f"\n{row['label']} | {a['free']:.6f} | {b['free']:.6f} | {b['free']-a['free']:+.6f} | **{row['value_ev']:+.6f}**"
    parts+=['按 ΔG 从低到高排列为 '+'、'.join(r['label'] for r in sorted(rows,key=lambda r:r['value_ev']))+'。只比较该步热力学，不代表动力学能垒或电化学活性。',
            f"**数据来源**　报告快照 {card['snapshot']}。opt/O2/OUTCAR 与 OSZICAR，优化收敛，最大力 {gas['force']:.5f} eV/Å，磁矩 {gas['spin']:.2f} μB，键长 {gas['bond']:.4f} Å。频率来源为 opt/O2/frac/OUTCAR。"]
    if (card.get('presentation') or {}).get('show_warnings', False):
        parts += [
            f"opt/O2/frac/POSCAR 与优化末态匹配，OUTCAR 中 {gas['scf']} 次电子迭代过程收敛。",
            f"理想气体平动、线性刚性转子（对称数 2）、三重态与 {gas['stretch']:.2f} cm⁻¹ 伸缩振动（含零点能）。其余五个外部模式不计入振动项。虚频绝对值（cm⁻¹）为 {frequencies(gas)}。K 网格 {gas['mesh']}，精度仍需核实。",
            '吸附态取优化 OUTCAR 的 TOTEN 加项目存档的振动校正（温度缺项按 298.15 K 处理）。各组按初态、末态列出。虚频可能影响结果，以下为初步比较。']
    for row in rows:
        parts.append('**free_energy/'+row['label']+'**\n\n'+'\n'.join(
            f"- {s['folder']}/{s['sub'] or '.'}/OUTCAR　{s['energy']:.8f} eV，{s['folder']}/frac（{str(s['temperature'])+' K' if s['temperature'] else '温度未存档'}）修正 {s['correction']:+.6f} eV，虚频绝对值（cm⁻¹）{frequencies(s)}"
            for s in row['states']))
    parts[2]='|' + parts[2].replace('\n','|\n|') + '|'
    return '\n\n'.join(parts)


def frequencies(row):
    return '、'.join(f'{x:.2f}' for x in row['imaginary']) or '无'


def chart(rows):
    import html
    lo=min(0,*[r['value_ev'] for r in rows])
    hi=max(0,*[r['value_ev'] for r in rows])
    scale=410/(hi-lo or 1)
    zero=170-lo*scale
    height=68+44*len(rows)
    svg=[f'<svg viewBox="0 0 690 {height}" width="100%" role="img" aria-label="配平反应自由能对比" xmlns="http://www.w3.org/2000/svg">',
         f'<rect width="690" height="{height}" rx="12" fill="#f4f8fc"/>',
         '<text x="18" y="26" font-size="15" fill="#213954">配平反应自由能 ΔG / eV</text>',
         f'<path d="M{zero} 40 V{height-24}" stroke="#728598"/><text x="{zero}" y="{height-7}" text-anchor="middle" font-size="12" fill="#526578">0</text>']
    best=min(r['value_ev'] for r in rows)
    for i,r in enumerate(rows):
        v=r['value_ev']
        x=zero+min(0,v)*scale
        y=44+44*i
        color='#087e75' if v==best else '#3867a4'
        svg.extend([f'<text x="18" y="{y+18}" font-size="14" fill="#213954">{html.escape(r["label"][:17])}</text>',
                    f'<rect x="{x}" y="{y}" width="{abs(v)*scale}" height="26" rx="4" fill="{color}"/>',
                    f'<text x="670" y="{y+19}" text-anchor="end" font-weight="bold" font-size="16" fill="{color}">{v:+.4f}</text>'])
    return ''.join(svg)+'</svg>'
