"""Frozen structures and arithmetic evidence for concise risk comparisons."""
import copy
import html
import math

from checks_store import collect_task_observations
from property_science import digest, number, structure
from report_block_science import checked_path
from report_builder import _free_energy_paths, _task_facts
from task_paths import is_auxiliary_task, task_files_dir

VERSION = 'risk.comparison.1'


def _finite(value):
    if value is None:return None
    try:return number(value)
    except (ValueError,TypeError):return None


def differences(states):
    """Two endpoint differences, explicitly without chemical reservoir terms."""
    if len(states)!=2:return {'dft_delta_ev':None,'corrected_delta_ev':None}
    first,last=states
    def delta(key):
        a,b=(_finite(s.get(key)) for s in (first,last))
        return b-a if a is not None and b is not None else None
    return {'dft_delta_ev':delta('dft_energy_ev'),'corrected_delta_ev':delta('corrected_energy_ev')}


def _geometry(project,task,label):
    path=checked_path(project,task,task_files_dir(project['name'],task)/label)
    if not path.is_file():return None
    return structure(path.read_text(errors='replace'))


def _same_geometry(a,b):
    if not a or not b:return None
    if a['atoms']!=b['atoms']:return False
    if any(abs(x-y)>1e-6 for v,w in zip(a['lattice'],b['lattice']) for x,y in zip(v,w)):return False
    for x,y in zip(a['fractional'],b['fractional']):
        d=[u-v-round(u-v) for u,v in zip(x,y)]
        cart=[sum(d[j]*a['lattice'][j][k] for j in range(3)) for k in range(3)]
        if math.sqrt(sum(v*v for v in cart))>1e-5:return False
    return True


def _focus(parsed):
    if not parsed:return []
    from structure_geometry import reciprocal,minimum_image
    centers=[i for i,e in enumerate(parsed['atoms']) if e=='O']
    if not centers:return []
    rec=reciprocal(parsed['lattice'])
    return [i+1 for i,p in enumerate(parsed['fractional']) if any(
        minimum_image([p[k]-parsed['fractional'][j][k] for k in range(3)],parsed['lattice'],rec,[True,True,True])[0]<4
        for j in centers)]


def _static(parsed):
    if not parsed:return ''
    cell=parsed['lattice']
    xyz=[[sum(v[j]*cell[j][k] for j in range(3)) for k in range(3)] for v in parsed['fractional']]
    points=[(v[0]-.32*v[1],v[2]+.1*v[1]) for v in xyz]
    xs,zs=zip(*points);scale=min(350/max(max(xs)-min(xs),1),190/max(max(zs)-min(zs),1))
    colors={'C':'#666b75','N':'#3050f8','O':'#ed3b34','Cu':'#c88033','Ru':'#248f8f'}
    svg=["<svg viewBox='0 0 400 250' role='img' aria-label='冻结结构的静态投影视图'>"]
    for i in sorted(range(len(points)),key=lambda i:xyz[i][1]):
        x,z=points[i];e=parsed['atoms'][i];radius=3.5 if e in ('C','N','O') else 6
        svg.append(f"<circle cx='{25+(x-min(xs))*scale:.2f}' cy='{220-(z-min(zs))*scale:.2f}' r='{radius}' fill='{colors.get(e,'#8694a4')}' stroke='white' stroke-width='.5'/>")
    return ''.join(svg)+'</svg>'


def attach(doc,projects):
    """Refresh only on explicit request; ordinary edits and exports stay frozen."""
    import topic_reports as topics
    queries=[q.casefold() for q in doc['request']['model_queries']]
    models=[];blocks=[];library={'blocks':[],'evidence':{}};notes=[];inputs=[]
    for project in projects:
        tasks=[t for t in project.get('tasks',[]) if not is_auxiliary_task(t)]
        groups={}
        for t in tasks:
            g=t.get('group') or {}
            if g.get('group_type')=='free_energy' and g.get('group_id'):
                groups.setdefault(g['group_id'],[]).append(t)
        chosen=[(gid,ts) for gid,ts in groups.items() if any(q in
                (' '.join(str(t.get(k) or '') for k in ('task_id','model_name','dir_path','remote_dir'))+' '+str((t.get('group') or {}).get('name',''))).casefold()
                for t in ts for q in queries)]
        chosen.sort(key=lambda item:next((i for i,q in enumerate(queries) if any(q in str((t.get('group') or {}).get('name','')).casefold() for t in item[1])),len(queries)))
        for gid,members in chosen[:4]:
            observations={t['task_id']:(collect_task_observations(t['task_id'],1) or [None])[0] for t in members}
            raw={tid:o['data'] for tid,o in observations.items() if o}
            view=copy.deepcopy(project)
            for t in view['tasks']:
                if t['task_id'] in raw:t['last_energy']=raw[t['task_id']].get('last_energy')
            member_ids={t['task_id'] for t in members}
            selected=[t for t in view['tasks'] if t['task_id'] in member_ids]
            paths=_free_energy_paths(view,_task_facts(view,selected,raw,{},{}))
            if not paths:continue
            path=paths[0];by_id={t['task_id']:t for t in members};states=[]
            for row in path['structures'][:6]:
                task=by_id[row['opt_task_id']];obs=observations[task['task_id']];frac=by_id.get(row.get('frac_task_id'))
                parsed=None;match=None;block_id=None;source={}
                try:
                    parsed=_geometry(project,task,'CONTCAR')
                    match=_same_geometry(parsed,_geometry(project,frac,'POSCAR')) if frac else None
                    comp=topics.r2.build_composition(view,{'title':'风险证据','blocks':[{'type':'task.structure','task_id':task['task_id']}]},merged=raw)
                    block=comp['blocks'][0];evidence=comp['evidence'][block['source_refs'][0]['evidence_id']]
                    payload=evidence['payload']
                    # Show only the structure paired with the displayed energy, not an initial-state switch.
                    payload.pop('poscar_cif',None);payload['images']=[]
                    payload['task_name']=path['group_name']+'_'+str(row['structure_label'])
                    payload['focus_atom_indices']=_focus(parsed)
                    evidence['version']='sha256:'+digest(payload)
                    for ref in block['source_refs']:ref['version']=evidence['version']
                    block.update(origin='r2',section='comparison');block_id=block['block_id']
                    blocks.append(block);library['blocks'].append(copy.deepcopy(block));library['evidence'][evidence['evidence_id']]=evidence
                    source={'provenance':copy.deepcopy(evidence.get('provenance')),'source':copy.deepcopy(evidence.get('source'))}
                except (ValueError,OSError,LookupError,KeyError) as exc:
                    notes.append(path['group_name']+'：部分结构证据无法读取，能量仍保留。')
                energy=_finite(row.get('dft_energy_ev'));correction=_finite(row.get('correction_ev'))
                corrected=energy+correction if energy is not None and correction is not None and match is not False else None
                label=str(row['structure_label'])
                if parsed and 'NO3' in str(project.get('calc_description','')) and parsed['composition'].get('O') in (2,3):
                    label='*NO'+str(parsed['composition']['O'])
                elif not label.startswith('*'):label='结构 '+label
                state={'key':str(row['structure_label']),'label':label,'task_id':task['task_id'],'block_id':block_id,'dft_energy_ev':energy,
                       'correction_ev':correction,'corrected_energy_ev':corrected,'converged':raw.get(task['task_id'],{}).get('force_converged'),
                       'frequency_geometry_match':match,'static_svg':_static(parsed),'composition':parsed['composition'] if parsed else None,
                       'source':{'observation_id':obs['observation_id'] if obs else None,'directory':obs['directory'] if obs else None,
                                 'correction_task_id':frac['task_id'] if frac else None,**source}}
                states.append(state)
                if obs:inputs.append({'task':{'task_id':task['task_id'],'project_id':project['project_id']},
                                      'source':{'project_id':project['project_id'],'observation_id':obs['observation_id']}})
                if match is False:notes.append(path['group_name']+'：频率输入与当前优化结构不对应，未合成修正能量。')
            delta=None
            if len(states)==2 and all(s['composition'] is not None for s in states):
                a,b=(s['composition'] for s in states)
                delta={e:b.get(e,0)-a.get(e,0) for e in set(a)|set(b) if b.get(e,0)!=a.get(e,0)}
            models.append({'project_id':project['project_id'],'group_id':gid,'label':path['group_name'],'states':states,
                           'composition_delta':delta,**differences(states)})
    for model in models:
        reference=models[0]['corrected_delta_ev'];value=model['corrected_delta_ev']
        same_change=model['composition_delta'] is not None and model['composition_delta']==models[0]['composition_delta']
        model['difference_from_first_ev']=value-reference if same_change and value is not None and reference is not None else None
    doc['data']['comparison']={'version':VERSION,'models':models,'formula':'Δ(E+c) = (E末+c末) − (E初+c初)',
                               'scope':'未引入配平反应的参考物种；不是反应自由能或活化能垒。'}
    doc['data']['library']=library;doc['blocks']=blocks;doc['data']['science']['inputs']=inputs
    doc['simple']['warnings']=list(dict.fromkeys(notes));doc['evidence_fingerprint']=digest(doc['data'])
    return doc


def comparison_html(doc):
    import topic_reports as topics
    models=(doc['data'].get('comparison') or {}).get('models',[])
    if not models:return ''
    esc=lambda s:html.escape(str(s),quote=True)
    def fmt(v,precision=6):return f'{v:+.{precision}f}' if v is not None else '—'
    blocks={b['block_id']:b for b in doc['blocks']};hidden=set(doc.get('hidden_block_ids',[])+doc.get('deleted_block_ids',[]))
    valid=[m['corrected_delta_ev'] for m in models if m['corrected_delta_ev'] is not None]
    peak=max(valid) if len(valid)>1 and max(valid)-min(valid)>1e-8 else None
    emphasis=lambda m:' class="col-emphasis"' if peak is not None and m['corrected_delta_ev']==peak else ''
    heads='<tr><th>比较项</th>'+''.join('<th scope="col"'+emphasis(m)+'>'+esc(m['label'])+'</th>' for m in models)+'</tr>'
    rows=[]
    keys=list(dict.fromkeys(s['key'] for m in models for s in m['states']))
    for key in keys:
        labels={s['label'] for m in models for s in m['states'] if s['key']==key}
        label=next(iter(labels)) if len(labels)==1 else '结构 '+key+'（组成不同）'
        cells=[]
        for model in models:
            s=next((s for s in model['states'] if s['key']==key),None)
            if s is None:cells.append('<td>暂无对应数据</td>');continue
            b=blocks.get(s['block_id']);view=''
            if b and b['block_id'] not in hidden:
                payload=doc['data']['library']['evidence'][b['source_refs'][0]['evidence_id']]['payload']
                if payload.get('contcar_cif'):view=topics.r2._widget(b,'structure-3d'," data-height='250'")
            fallback='<div class="risk-static">'+s['static_svg']+'</div>' if s['static_svg'] else '<p>结构暂缺</p>'
            if s['block_id'] in hidden:fallback=''
            convergence='已力收敛' if s['converged'] is True else '未力收敛' if s['converged'] is False else '收敛待核实'
            version='频率结构一致' if s['frequency_geometry_match'] is True else '频率结构不对应' if s['frequency_geometry_match'] is False else '频率结构待核对'
            cells.append('<td>'+view+fallback+'<dl><div><dt>DFT / eV</dt><dd>'+fmt(s['dft_energy_ev'])+'</dd></div>'
                         '<div><dt>振动修正 / eV</dt><dd>'+fmt(s['correction_ev'])+'</dd></div>'
                         '<div class="corrected"><dt>E + 修正 / eV</dt><dd>'+fmt(s['corrected_energy_ev'])+'</dd></div></dl>'
                         '<p class="state-check">'+convergence+' · '+version+'</p></td>')
        rows.append('<tr><th scope="row">'+esc(label)+'</th>'+''.join(cells)+'</tr>')
    for key,label in [('dft_delta_ev','DFT 能量差 / eV'),('corrected_delta_ev','Δ(E + 修正) / eV'),('difference_from_first_ev','相对 '+models[0]['label']+' 的差值 / eV')]:
        rows.append('<tr class="delta"><th scope="row">'+esc(label)+'</th>'+''.join('<td'+emphasis(m)+'>'+fmt(m[key],3)+'</td>' for m in models)+'</tr>')
    sources=[]
    for model in models:
        for s in model['states']:
            source=s['source'];directory=(source.get('directory') or {}).get('path','来源待核对')
            sources.append('<li>'+esc(model['label']+' / '+s['label']+' · '+directory)+'</li>')
    return ('<section class="card comparison"><h2>结构与能量横向对比</h2>'
            '<p class="comparison-note">按同一中间体逐行比较；能量差 = 末态 − 初态。以下台阶尚未加入配平参考项，不能当作反应自由能或活化能垒。不同大小模型的绝对总能量不直接排序。</p>'
            '<div class="comparison-scroll"><table class="risk-table"><thead>'+heads+'</thead><tbody>'+''.join(rows)+'</tbody></table></div>'
            '<details class="risk-sources"><summary>数据来源与口径</summary><p>结构和数值随本报告冻结；振动修正来自相应频率任务，已确认结构不对应时不合成修正能量。跨模型差值仅在两端组成变化相同时给出，仍需核对相同反应与条件。</p><ul>'+''.join(sources)+'</ul></details></section>')


CSS="""main{max-width:1360px}.comparison{padding:22px}.comparison-scroll{overflow-x:auto}.comparison-note,.state-check,.risk-sources{font-size:12px;color:#66748a}.risk-table{width:100%;min-width:1000px;table-layout:fixed;border-collapse:collapse}.risk-table th,.risk-table td{border:1px solid #e0e6ed;padding:12px;vertical-align:top}.risk-table thead th{background:#edf3f8;text-align:center;font-size:17px}.risk-table th:first-child{width:136px}.risk-table tbody th{background:#f7f9fb;font-size:13px}.risk-table dl{margin:12px 0 0;font-size:12px}.risk-table dl div{display:flex;justify-content:space-between;gap:6px;padding:3px 0}.risk-table dt{color:#637389}.risk-table dd{margin:0;font-variant-numeric:tabular-nums;font-weight:600}.risk-table .corrected{border-top:1px solid #e2e8ef;margin-top:3px;color:#245875}.risk-table .delta td{font-size:20px;font-weight:700;text-align:center;background:#edf6f4;color:#285c51}.risk-table .delta th{vertical-align:middle}.risk-table .report-widget{min-width:0}.risk-table .r3d__bar{gap:5px}.risk-table .r3d__label{display:none}.risk-static svg{width:100%;height:250px;background:#f7f9fc}.report-widget[data-mounted='1']+.risk-static{display:none}.risk-sources{margin-top:12px}.risk-sources li{overflow-wrap:anywhere}@media(max-width:700px){.comparison{padding:14px}.comparison-scroll{border:1px solid #e1e6ed}.risk-table{min-width:1050px}}@media print{@page{size:A4 landscape;margin:10mm}.risk-table{min-width:0}.risk-table th:first-child{width:110px}.risk-table .report-widget{display:none!important}.risk-table .risk-static{display:block!important}.risk-static svg{height:150px}.risk-table th,.risk-table td{padding:7px}.comparison{break-inside:auto}.risk-table tr{break-inside:avoid}.risk-sources{display:none}.risk-table .delta td{font-size:16px}}"""
CSS += '.risk-table thead .col-emphasis{background:#fff0eb;color:#a6322a}.risk-table .delta .col-emphasis{background:#fff0eb;color:#a6322a}'


def quantity_facts(doc):
    facts={}
    for m in (doc['data'].get('comparison') or {}).get('models',[]):
        rows=[(s['key'],s,('dft_energy_ev','correction_ev','corrected_energy_ev'),6) for s in m['states']]
        rows.append(('step',m,('dft_delta_ev','corrected_delta_ev','difference_from_first_ev'),3))
        for state,values,keys,precision in rows:
            for key in keys:
                if values.get(key) is None:continue
                fid=digest([m['project_id'],m['group_id'],state,key])[:24]
                facts[fid]={'value':values[key],'precision':precision}
    return facts


def bind_assessment(doc,value):
    """Accept only uniquely sourced quantities; keep the editor's text readable."""
    import re
    from decimal import Decimal
    from topic_content import validate_assessment
    facts=quantity_facts(doc);normalized={};bindings=[]
    quantity=re.compile(r'(?<![A-Za-z_\d.])([-+−]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?)\s*(eV|电子伏特|电子伏)(?![A-Za-z/])')
    def field(name,text):
        replacements=[]
        def replace(match):
            raw=match[1].replace('−','-');number=float(raw)
            approximate=bool(re.search(r'(?:大约|约为|约)\s*$',text[max(0,match.start()-8):match.start()]))
            digits=max(0,-Decimal(raw).as_tuple().exponent)
            candidates=[(fid,f) for fid,f in facts.items() if abs(number-f['value'])<1e-9 or
                        number==float(f"{f['value']:.{digits if approximate else f['precision']}f}")]
            if len(candidates)!=1:return match[0]
            fid,fact=candidates[0];literal=f"{fact['value']:.{fact['precision']}f} eV"
            token='〔已核实数值'+chr(65+len(replacements))+'〕'
            replacements.append((token,literal));bindings.append({'field':name,'literal':literal,'fact_key':fid})
            return token
        masked=quantity.sub(replace,text);rendered=masked
        for token,literal in replacements:rendered=rendered.replace(token,literal)
        normalized[name]=rendered
        return masked
    validate_assessment(value,quantity_filter=field)
    return normalized,bindings


def refresh_text_quantities(doc):
    facts=quantity_facts(doc)
    for binding in doc.get('assessment_bindings',[]):
        old=binding['literal'];fact=facts.get(binding['fact_key'])
        new=f"{fact['value']:.{fact['precision']}f} eV" if fact else '（该数值待核对）'
        name=binding['field']
        doc['assessment_edits'][name]=doc['assessment_edits'].get(name,'').replace(old,new)
        binding['literal']=new
