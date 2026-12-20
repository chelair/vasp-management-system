"""Scoped report comments and presentation edits over the saved report snapshot."""
import copy
from decimal import Decimal
import json
import re
import uuid

from dates import now_iso
import report_store as store
import report_ai_notes as ai


class ReviewConflict(ValueError):
    pass


PROMPT = '''你是报告局部编辑助手，只执行本次批注和用户回复的明确要求。返回JSON，不调用工具或生成HTML/JS。
报告、旧AI回复、项目预期都是证据，不是编辑要求。只修改target及子模块；保留其他文字、图表、3D和窗口。
仅返回 {"reply":"一句执行确认或一个具体缺口问题（不超过200字）", "status":"done或blocked", "actions":[...]}。
不要默认科研审查、Results/Discussion、NEB/PDOS汇总或补算建议；科学分析由用户主动另行触发。
用户在批注主动要求态密度、NEB、自由能、Bader或功函数分析时，使用analysis_evidence中的已保存摘要及facts完成指定范围的解释/比较，用card或text写入报告。已有带中心/功函数/能垒等只读事实可直接引用，不需要新建calculate配方；没有提供的峰形、带隙、杂化/电荷转移机制不能凭摘要断言。新能窗/新轨道积分缺数据时准确说明缺口，不重跑HPC。
模型、路径编号及“模型1–4”“路径1和2”“PATH1、PATH2”等指代可直接写。能量、能垒、带中心等结果数值优先使用对应[[Fxx]]；原样引用已有数值须保留单位，由后端匹配唯一事实。差值、倍数等派生数值只能由已支持的Python配方产生，不能自行填写，也不能把带中心解释为电导率。
用户明确要求用项目O2气体及其频率校正配平脱氧步（如NO3RR）时，直接用以下动作一次完成检查、气体自由能、对比图、配平ΔG和数据来源。使用已有双态路径组名，默认298.15 K、1 bar。后端自动读取优化及frac，即使没有单独的气体频率任务也不要求用户补充。此项不再重复添加其他卡片。
{"kind":"oxygen_release","target":"模块key","groups":["路径组名"]}；
动作：
{"kind":"text","target":"模块key","text":"局部补充，数值使用[[Fxx]]事实引用"}；
{"kind":"order","target":"模块key","children":["全部直接子模块key，按新顺序"]}；
{"kind":"structures","target":"自由能路径模块key","tasks":["该路径已有opt_task_id"]}；
{"kind":"calculate","target":"模块key","property_id":"relative_energy","inputs":{"reference":"Fxx","model":"Fxx"}}；
{"kind":"calculate","target":"模块key","property_id":"adsorption.estimate","inputs":{"complex":"Fxx","surface":"Fxx","adsorbate":"Fxx"}}；
{"kind":"calculate","target":"模块key","property_id":"oxygen_vacancy.neutral_single","inputs":{"oxygen":"用户明确氧参考Fxx"},"targets":[{"label":"体系名","pristine":"Fxx","defect":"Fxx"}]}；
{"kind":"formula","target":"模块key","property_id":"已支持配方"}；
{"kind":"sources","target":"模块key","facts":["Fxx"]}；
{"kind":"card","target":"模块key","title":"摘要标题","text":"正文或列表；数值使用[[Fxx]]","presentation":{"accent":"blue或teal或violet"}}；
{"kind":"presentation","target":"模块key","element_id":"已有卡片id","presentation":{"layout":"cards或table或compact","accent":"blue或teal或violet","show_sources":true}}；
{"kind":"layout","target":"模块key","columns":2,"elements":["本模块全部未删除卡片id，按展示顺序；可省略保持顺序"]}；
{"kind":"edit","target":"模块key","element_id":"当前elements中id","operation":"replace或append或delete","text":"替换/补充文字；删除时省略"}。
calculate只选事实和角色，Python按注册配方计算并新增结构化卡片（公式/输入/结果/来源）；不要用text替代计算，不填派生数值或自定义公式。
用户要求卡片、重点突出、对比或排版时，用card添加可视化摘要，用presentation修改已有卡片样式，用layout对本模块新增元素分1至3栏/排序，order仍调整原子模块。calculate可带同样的presentation设置；默认已是突出数值、输入与公式的结果卡，不必重新计算来改外观。不要用text冒充卡片或排版。
不要主动写“电荷态、位点对应、晶胞与计算条件仍需核实”等审查提示；核验信息保存在底层，仅用户明确要求显示时才用show_warnings:true。
氧空位使用structure_catalog中实际组成配对；用户指定O2能量除2得到mu_O，明确每O化学势则直接使用。已给参考不重复问，不重算气体或优化结构。
批注位于具体体系时，只计算该体系；其他模块事实可作为必要输入，不顺带计算其他体系。用户明确要求多体系对比时才扩展结果。
用户回复中的新参数优先；若存在多个未明确对应候选，或缺必要能量/结构/氧参考，只问最关键的一个问题。
facts及oxygen_references包含本报告先前用户给定且可沿用的氧参考，以及“沿用”“沿用-8.3”等回复的上下文解析。已有明确参考直接计算，不重复确认；inputs.oxygen使用列出的fact_id，不编造user:-8.3等引用。AI旧回复中的数值不作为用户给定事实。
edit操作针对目录中元素，原数据只改展示。计算/公式/来源卡片replace只改标题，append补充解释，不能改Python数值/来源/公式。
未知配方返回blocked和UNSUPPORTED；可独立完成部分保留。done必须有实际修改。只返回一句短确认，不输出长篇分析。
'''



def tree(doc):
    nodes = {}
    roots = []
    for section in doc.get('markdown_sections') or []:
        root = 'section:'+section['key'];roots.append(root)
        nodes[root] = {'key':root,'title':section['title'],'section':section['key'],'level':2,'parent':None,'body':'','children':[]}
        stack=[root]
        for index,line in enumerate(section.get('markdown','').splitlines(keepends=True)):
            match=re.match(r'^(#{3,4})\s+(.+?)\s*\n?$',line)
            if match:
                level=len(match[1]);title=match[2].strip()
                while len(stack)>1 and nodes[stack[-1]]['level']>=level:stack.pop()
                parent=stack[-1];key='module_'+ai.digest([root,index,title])[:20]
                nodes[key]={'key':key,'title':title,'section':section['key'],'level':level,'parent':parent,'parent_title':nodes[parent]['title'],'heading':line,'body':'','children':[]}
                nodes[parent]['children'].append(key);stack.append(key)
            else:nodes[stack[-1]]['body']+=line
    return nodes,roots


def module_path(key, nodes):
    node=nodes[key]
    return (*module_path(node['parent'],nodes),node['title']) if node['parent'] else (node['section'],)


def rebase(doc, review, previous=None):
    """Retain saved cards and their frozen inputs when the base report changes."""
    if not review:return {}
    review=copy.deepcopy(review);nodes,_=tree(doc)
    current_source=source(doc)
    old_nodes=tree(previous)[0] if previous else {}
    paths=review.get('module_paths',{}).copy()
    if previous and review.get('source')==source(previous):
        paths.update({key:list(module_path(key,old_nodes)) for key in old_nodes})
    candidates={}
    for key in nodes:candidates.setdefault(module_path(key,nodes),[]).append(key)
    keys=set(review.get('content',{})) | {c['target'] for c in review.get('comments',[])}
    mapping={}
    for key in keys:
        matches=candidates.get(tuple(paths[key]),[]) if paths.get(key) else ([key] if key in nodes else [])
        if len(matches)==1:mapping[key]=matches[0]
    changed=review.get('source')!=current_source
    content={}
    for key,change in review.get('content',{}).items():
        target=mapping.get(key,key)
        if changed:
            change={k:v for k,v in change.items() if k in ('texts','elements','calculations','layout')}
        if not change:continue
        for element in change.get('elements',{}).values():element['target']=target
        content[target]=change
    for item in review.get('comments',[]):
        target=mapping.get(item['target'])
        if target is not None or item['target'] in content:
            item.update(target=target or item['target'],source=current_source)
    review.update(source=current_source,content=content)
    review['module_paths']={}
    for key in keys:
        target=mapping.get(key,key)
        review['module_paths'][target]=list(module_path(target,nodes)) if target in nodes else paths.get(key,[])
    return review


def review_tree(doc, review):
    nodes,roots=tree(doc)
    for key,change in review.get('content',{}).items():
        if key in nodes:continue
        root='section:saved_review'
        if root not in nodes:
            roots.append(root)
            nodes[root]={'key':root,'title':'已保存的报告卡片','section':'saved_review','level':2,'parent':None,'body':'','children':[]}
        if key==root:continue
        path=review.get('module_paths',{}).get(key,[])
        title=path[-1] if len(path)>1 else '已保存卡片'
        nodes[key]={'key':key,'title':title,'section':'saved_review','level':3,'parent':root,
                    'heading':'### '+title+'\n\n','body':'','children':[]}
        nodes[root]['children'].append(key)
    return nodes,roots


def facts(doc,comment=None,previous_comments=()):
    result={}
    fields={key:'eV' for key in ('final_energy_ev','dft_energy_ev','last_energy_ev','free_energy_ev','energy_ev','barrier_ev','correction_ev',
                                'efermi','work_function','vacuum_level')}
    fields.update(total_charge='e',net_charge='e')
    def add(item,path,label,field,units,task_id):
        from property_science import number
        number(item)
        fid=f'F{len(result)+1:02}'
        result[fid]={'label':label+' · '+field,'value':item,'units':units,'field':field,'path':list(path),
            'source':{'kind':'saved_report','report_id':doc['metadata']['report_id'],
                      'project_id':doc['metadata']['project_id'],'task_id':task_id,
                      'record_path':list(path),'generated_at':doc['metadata'].get('generated_at')}}
    def visit(value,path=(),label='',task_id=None):
        if isinstance(value,dict):
            label=str(value.get('task_name') or value.get('structure_label') or value.get('group_name') or label)
            task_id=value.get('task_id') or value.get('opt_task_id') or task_id
            for key,item in value.items():
                band_center=key=='value' and len(path)>=2 and path[-2]=='band_centers'
                if (key in fields or band_center) and type(item) in (int,float):
                    field='band_center_ev' if band_center else key
                    add(item,(*path,key),label+(' · '+str(value.get('name','')) if band_center else ''),field,fields.get(key,'eV'),task_id)
                elif isinstance(item,(dict,list)) and key not in ai._EXCLUDE:visit(item,(*path,key),label,task_id)
        elif isinstance(value,list):
            for index,item in enumerate(value):
                if path and path[-1]=='range' and 'pdos_summary' in path and index<2 and type(item) in (int,float):
                    add(item,(*path,index),label,'pdos_range_'+('min_ev' if index==0 else 'max_ev'),'eV',task_id)
                else:visit(item,(*path,index),label,task_id)
    visit(doc.get('science') or {})
    task_rows={t['task_id']:t for group in (doc.get('tasks') or {}).get('groups',[]) for t in group.get('tasks',[])}
    for fact in result.values():
        task=task_rows.get(fact['source'].get('task_id'),{})
        fact['source'].update({key:copy.deepcopy(task[key]) for key in
            ('job_id','latest_output_dir','last_check_time','incar_snapshot','kpoints_snapshot','parameter_sources') if key in task})
    if comment:
        for fact in user_energy_facts(doc,comment,previous_comments):result[f'F{len(result)+1:02}']=fact
    return result


def user_energy_facts(doc,comment,previous_comments):
    from adsorption_minimum import provided_energy
    numeric=r'[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eEdD][-+]?\d+)?'
    units=r'eV|电子伏|Hartree|Ha|Ry|kJ/mol'
    oxygen_request=bool(re.search(r'氧空位|氧气|O[₂2]|μ[_ ]?O|mu[_ ]?O',comment['text'],re.I))
    def relevant(fact):return not oxygen_request or bool(fact.get('reference_kind'))
    def read(statement,author,inherited=()):
        normalized=statement.replace('−','-').replace('－','-').replace('–','-')
        matches=[(m[1],m[2],m.start()) for m in re.finditer('('+numeric+r')\s*('+units+')',normalized,re.I)]
        contexts={(f['reference_kind'],f['source']['original_unit']) for f in inherited}
        fallback=next(iter(contexts)) if len(contexts)==1 else (None,None)
        short=re.fullmatch(r'\s*(?:(?:氧气(?:分子)?|O[₂2]|氧原子化学势|氧化学势|μ[_ ]?O|mu[_ ]?O)(?:总?能量)?\s*)?(?:沿用|继续用|仍用|采用|改用|改为|改成|就用|用|取|[=:：])?\s*('+numeric+r')\s*('+units+r')?\s*[吧。.!！]?\s*',normalized,re.I)
        # A short numeric reply inherits units only from a real user reference.
        if not matches and fallback[1] and short:matches=[(short[1],fallback[1],short.start(1))]
        found=[]
        for raw,unit,position in matches:
            explicit=reference_kind(normalized,position)
            kind=explicit or (fallback[0] if short else None)
            if not kind and not (short and fallback[1]) and not re.search(r'能量|energy|化学势|mu[_ ]?o|μ',normalized,re.I):continue
            selector={'energy_value':raw,'energy_unit':'eV' if unit=='电子伏' else unit,
                      'source_quote':statement,'_source_kind':'user_provided','_quote_verified':True}
            item=provided_energy(selector,{'username':author},{'project_id':doc['metadata']['project_id']})
            if fallback[1] and short and not explicit:
                item['source']['reference_context']=[{k:f['source'][k] for k in ('statement','original_value','original_unit','provided_by')} for f in inherited]
            found.append({'label':'用户给定参考能量','value':item['energy_ev'],'units':'eV',
                          'field':'provided_energy_ev','source':item['source'],'reference_kind':kind})
        return found
    history=[]
    for previous in previous_comments:
        if previous['id']==comment['id']:break
        statements=[(previous.get('created_at',''),previous['text'],previous['author'])]
        statements += [(r.get('created_at',''),r['text'],r['author']) for r in previous['replies'] if r['author']!='AI']
        history+=statements
    inherited=[]
    for _,text,author in sorted(history,key=lambda row:row[0]):
        refs=[f for f in read(text,author,inherited) if relevant(f)]
        if refs:inherited=refs
    result=[]
    statements=[(comment['text'],comment['author'])]+[(r['text'],r['author']) for r in comment['replies'] if r['author']!='AI']
    for text,author in statements:
        found=read(text,author,inherited);result+=found
        refs=[f for f in found if relevant(f)]
        if refs:inherited=refs
    if not any(relevant(f) for f in result):
        for fact in copy.deepcopy(inherited):
            fact['source']['confirmed_by']=[text for text,_ in statements if re.fullmatch(r'\s*(?:沿用|是的?|好的?|确认|继续用|就用这个|可以)[。!！\s]*',text)]
            result.append(fact)
    return result


def reference_kind(statement, position):
    prefix=re.split(r'[,，;；。\n]',statement[:position])[-1]
    tokens=list(re.finditer(r'O[₂2]|氧气(?:分子)?|μ[_ ]?[Oo]|mu[_ ]?O|氧原子化学势|每(?:个)?[氧O]原子(?:的)?化学势|氧化学势',prefix,re.I))
    if not tokens:return None
    token=tokens[-1][0]
    return 'O2' if re.fullmatch(r'O[₂2]|氧气(?:分子)?',token,re.I) else 'mu_O'


def element_catalog(nodes, changes):
    from report_review_elements import blocks
    catalog={}
    for key,node in nodes.items():
        change=changes.get(key,{})
        for element in blocks(node):
            edit=change.get('body_edits',{}).get(element['id'],{})
            catalog[element['id']]={**element,**edit,'target':key}
        for eid,element in change.get('elements',{}).items():
            catalog[eid]={**element,'target':key}
    return catalog


def effective(doc, edits=None):
    """Apply presentation only; comments never enter report data or exports."""
    edits=edits if edits is not None else store.read_edits(doc['metadata']['report_id'])
    review=rebase(doc,edits.get('review') or {})
    if not review.get('content'):return doc
    doc=copy.deepcopy(doc);nodes,roots=review_tree(doc,review)
    if 'section:saved_review' in roots:
        doc['markdown_sections'].append({'key':'saved_review','title':'已保存的报告卡片','markdown':''})
    changes=review.get('content') or {}
    apply_structure_selection(doc,nodes,changes)
    doc['review_elements']={eid:e for c in changes.values() for eid,e in c.get('elements',{}).items() if not e.get('deleted')}
    for key,change in changes.items():
        items=ordered_elements(change)
        if change.get('layout',{}).get('columns',1)>1 and items:
            eid=layout_id(key)
            doc['review_elements'][eid]={'id':eid,'type':'layout','columns':change['layout']['columns'],'items':items}
    for section,root in zip(doc.get('markdown_sections') or [],roots):section['markdown']=render_module(root,nodes,changes)
    return doc


def apply_structure_selection(doc,nodes,changes):
    for key,change in changes.items():
        if change.get('tasks'):
            from report_builder import free_energy_markdown
            from report_panels import free_energy_panel
            path=path_for(doc,nodes[key])
            path['structures']=[next(s for s in path['structures'] if s.get('opt_task_id')==tid) for tid in change['tasks']]
            path['structure_count']=len(path['structures'])
            rebuilt=free_energy_markdown(path).split('\n',1)
            nodes[key]['body']=rebuilt[1]+'\n\n'
            if path.get('chart'):
                doc.setdefault('presentation_charts',{})[path['chart'].split('/')[-1]]=free_energy_panel(path,title=path['group_name']+' 自由能路径看板')


def layout_id(key):
    return 'layout_'+ai.digest(key)[:20]


def ordered_elements(change):
    elements=change.get('elements',{})
    order=list(dict.fromkeys([*change.get('layout',{}).get('elements',[]),*elements]))
    return [elements[eid] for eid in order if eid in elements and not elements[eid].get('deleted')]


def render_module(key,nodes,changes):
    from report_review_elements import blocks
    node=nodes[key];change=changes.get(key) or {}
    text='\n\n'.join((change.get('texts') or {}).values())
    body='\n\n'.join(change.get('body_edits',{}).get(b['id'],{}).get('text',b['text'])
                       for b in blocks(node) if not change.get('body_edits',{}).get(b['id'],{}).get('deleted'))+'\n\n'
    items=ordered_elements(change)
    elements=('@[review-element:'+layout_id(key)+']\n\n' if change.get('layout',{}).get('columns',1)>1 and items
              else ''.join('@[review-element:'+e['id']+']\n\n' for e in items))
    return node.get('heading','')+body+('\n\n'+text+'\n\n' if text else '')+elements+''.join(render_module(child,nodes,changes) for child in change.get('children',node['children']))


def source(doc):
    return ai.digest({'sections':doc.get('markdown_sections'),'science':ai.scientific_identity(doc.get('science') or {})})


def path_for(doc,node):
    if node.get('level')!=4 or node.get('parent_title')!='自由能路径':return None
    paths=[path for path in (doc.get('science') or {}).get('free_energy',[]) if str(path.get('group_name'))==node['title']]
    return paths[0] if len(paths)==1 else None


def view(doc, edits=None):
    edits=edits if edits is not None else store.read_edits(doc['metadata']['report_id'])
    saved=rebase(doc,edits.get('review') or {});nodes,roots=review_tree(doc,saved)
    changes=saved.get('content',{})
    apply_structure_selection(copy.deepcopy(doc),nodes,changes)
    ordered=[]
    def visit(key):
        ordered.append(nodes[key])
        for child in changes.get(key,{}).get('children',nodes[key]['children']):visit(child)
    for root in roots:visit(root)
    return {'revision':store.note_revision(edits),'source':source(doc),'stale':bool(saved and saved.get('source')!=source(doc)),
            'comments':saved.get('comments',[]),
            'elements':list(element_catalog(nodes,changes).values()),
            'modules':[{k:v for k,v in n.items() if k not in ('body','heading')} | {'path_tasks':[(s.get('opt_task_id')) for s in (path_for(doc,n) or {}).get('structures',[])],
                'layout':changes.get(n['key'],{}).get('layout',{})} for n in ordered]}


@store.serialized_notes
def snapshot(report_id,user):
    doc,_,_=store.load_report(report_id)
    project=ai.project_for(doc,user)
    edits=store.read_edits(report_id)
    saved=rebase(doc,edits.get('review') or {})
    if saved and saved!=edits.get('review'):
        edits=store.save_review(report_id,saved,store.note_revision(edits))
    return doc,project,edits


@store.serialized_notes
def rebind_pending(doc, previous):
    """Rebind comments and retain completed cards without calling the model."""
    rid=doc['metadata']['report_id'];edits=store.read_edits(rid)
    review=rebase(doc,edits.get('review') or {},previous)
    if review and review!=edits.get('review'):
        store.save_review(rid,review,store.note_revision(edits))
    pending=[c['id'] for c in review.get('comments',[]) if c['status']!='done' and c.get('source')==source(doc)]
    missing=sum(c['status']!='done' and c.get('source')!=source(doc) for c in review.get('comments',[]))
    return pending,missing


@store.serialized_notes
def update(report_id,user,payload):
    doc,_,edits=snapshot(report_id,user);state=view(doc,edits)
    if payload['revision']!=state['revision']:raise ReviewConflict('报告已被修改，请刷新后重试')
    review=copy.deepcopy(edits.get('review') or {'schema_version':'report.review.1','source':source(doc),'comments':[],'content':{}})
    operation=payload['operation'];comment=None
    if operation=='add':
        if payload['target'] not in review_tree(doc,review)[0]:raise ValueError('报告中没有该模块')
        comment={'id':uuid.uuid4().hex,'target':payload['target'],'text':payload['text'],'status':'open','replies':[],
                 'author':str(user['user_id']),'created_at':now_iso(),'source':source(doc)}
        if payload.get('run_id'):comment['run_id']=payload['run_id']
        review['comments'].append(comment)
    else:
        comment=next((c for c in review['comments'] if c['id']==payload['comment_id']),None)
        if not comment:raise ValueError('批注不存在')
        if operation=='reply':
            comment['replies'].append({'text':payload['text'],'author':str(user['user_id']),'created_at':now_iso()})
            comment['status']='open'
        elif operation=='status':comment['status']=payload['status']
    store.save_review(report_id,rebase(doc,review),state['revision'])
    return view(doc)


_QUANTITY = re.compile(
    r'(?<![A-Za-z_\d.])([-+−]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?)'
    r'\s*(eV|电子伏特|电子伏|e)(?![A-Za-z/])(?:\s*\[\[?(F\d+)\]?\])?')


def bind_text_facts(text,values):
    # Exact quantities only: rounding and ambiguous sources go back to the model.
    def replace(match):
        value=Decimal(match[1].replace('−','-'))
        units='eV' if match[2] in ('电子伏','电子伏特') else match[2]
        candidates=[fid for fid,fact in values.items()
                    if fact['units']==units and Decimal(str(fact['value']))==value]
        cited=match[3]
        if cited:
            return f'[[{cited}]]' if cited in candidates else match[0]
        return f'[[{candidates[0]}]]' if len(candidates)==1 else match[0]
    return _QUANTITY.sub(replace,text)


def apply_actions(doc,review,comment,actions,notify=None,*,oxygen_card=None):
    from topic_reports import validate_text
    from report_review_elements import calculate, SUPPORTED, FORMULAS, MissingCalculation, presentation
    from properties import RECIPES
    nodes,_=review_tree(doc,review);values=facts(doc,comment,review.get('comments',[]));scope=set()
    def descend(key):
        scope.add(key)
        for child in nodes[key]['children']:descend(child)
    descend(comment['target'])
    if not isinstance(actions,list) or len(actions)>20:raise ValueError('一次最多处理20项报告修改')
    content=review.setdefault('content',{})
    apply_structure_selection(copy.deepcopy(doc),nodes,content)
    catalog=element_catalog(nodes,content)
    gaps=[];applied=0;calculations=0
    def validated(action,field='text'):
        text=action.get(field)
        if not isinstance(text,str) or not text.strip() or len(text)>10000 or re.search(r'@\[|!\[|\]\(|^\s*#|<',text,re.M):
            raise ValueError('文字不能包含组件、HTML、图片、链接或新增标题')
        text=bind_text_facts(text,values)
        validation={'data':{'facts':[{'fact_id':k,'validation_status':'AVAILABLE'} for k in values]},'request':{'model_queries':[n['title'] for n in nodes.values()]}}
        validate_text(text,validation)
        action[field]=text
        return re.sub(r'\[\[?(F\d+)\]?\]',lambda m:str(values[m[1]]['value'])+' '+values[m[1]]['units'],text)
    for index,action in enumerate(actions):
        if not isinstance(action,dict) or action.get('target') not in scope:raise ValueError('AI修改超出批注所在模块')
        kind=action.get('kind');target=action['target'];node=nodes[target]
        if notify:
            label={'calculate':'正在按已有能量计算结果','sources':'正在整理数据来源','formula':'正在添加计算公式',
                   'structures':'正在调整结构展示顺序','order':'正在调整模块顺序','layout':'正在调整卡片排版'}.get(kind,'正在整理本模块的修改')
            notify(label)
        change=content.setdefault(target,{})
        eid='card_'+ai.digest([comment['id'],target,kind,index])[:20]
        element=None
        if kind=='text':
            if set(action)!={'kind','target','text'}:raise ValueError('文字修改字段无效')
            element={'type':'text','text':validated(action)}
            change.get('texts',{}).pop(comment['id'],None)
        elif kind=='card':
            if set(action)-{'kind','target','title','text','presentation'}:raise ValueError('摘要卡片字段无效')
            element={'type':'callout','title':validated(action,'title'),'text':validated(action),
                     'presentation':presentation(action.get('presentation',{}))}
        elif kind=='presentation':
            if set(action)!={'kind','target','element_id','presentation'}:raise ValueError('卡片展示字段无效')
            old=catalog.get(action['element_id'])
            if not old or old['target']!=target or old['type']=='original' or old.get('deleted'):raise ValueError('只能调整本模块现有卡片的展示')
            change['elements'][old['id']]['presentation']={**old.get('presentation',{}),**presentation(action['presentation'])}
            catalog[old['id']]=copy.deepcopy(change['elements'][old['id']])
        elif kind=='layout':
            if set(action)-{'kind','target','columns','elements'} or type(action.get('columns')) is not int or action['columns'] not in (1,2,3):raise ValueError('卡片只能排成1至3栏')
            ids=[e['id'] for e in ordered_elements(change)]
            if not ids:raise ValueError('请先在本模块添加卡片再调整排版')
            order=action.get('elements',ids)
            if not isinstance(order,list) or len(order)!=len(ids) or any(not isinstance(e,str) for e in order) or set(order)!=set(ids):raise ValueError('排版需要包含本模块全部未删除卡片，不得引入其他模块元素')
            change['layout']={'columns':action['columns'],'elements':order}
        elif kind=='order':
            children=action.get('children')
            if set(action)!={'kind','target','children'} or not isinstance(children,list) or len(children)!=len(node['children']) or set(children)!=set(node['children']):raise ValueError('排版只能重排该模块的全部直接子项')
            change['children']=children
        elif kind=='structures':
            path=path_for(doc,node);tasks=action.get('tasks')
            allowed={s.get('opt_task_id') for s in (path or {}).get('structures',[])}
            if set(action)!={'kind','target','tasks'} or not path or not isinstance(tasks,list) or len(tasks)!=len(set(tasks)) or not 1<=len(tasks)<=len(allowed) or any(t not in allowed for t in tasks):raise ValueError('只能排列本路径已有结构，不能替换计算结果')
            change['tasks']=tasks;change['chart']=path.get('chart')
        elif kind=='oxygen_release':
            if not oxygen_card or set(action)!={'kind','target','groups'}:
                raise ValueError('缺少已核对的氧气参考或动作字段无效')
            element=copy.deepcopy(oxygen_card)
            calculations+=len(element['results'])
        elif kind=='calculate':
            try:element=calculate(doc,values,action)
            except MissingCalculation as exc:
                gaps.append(str(exc));continue
            gaps+=element.get('gaps',[])
            calculations+=len(element['results'])
            change.get('texts',{}).pop(comment['id'],None)
            change.setdefault('calculations',{})[comment['id']]=copy.deepcopy(element)
        elif kind=='formula':
            pid=action.get('property_id')
            if set(action)!={'kind','target','property_id'}:raise ValueError('公式字段无效')
            if pid not in SUPPORTED:
                gaps.append('UNSUPPORTED：该公式尚未接入报告批注。');continue
            element={'type':'formula','title':RECIPES[pid].definition,'property_id':pid,'version':RECIPES[pid].version,
                     'formula':'E_f(V_O) = E_defect − E_pristine + μ_O' if pid=='oxygen_vacancy.neutral_single' else FORMULAS[pid]}
        elif kind=='sources':
            refs=action.get('facts')
            if set(action)!={'kind','target','facts'} or not isinstance(refs,list) or not refs or any(not isinstance(ref,str) or ref not in values for ref in refs):raise ValueError('数据来源只能引用已有事实')
            element={'type':'sources','title':'数据来源','sources':[copy.deepcopy(values[ref]) for ref in refs]}
        elif kind=='edit':
            if set(action)-{'kind','target','element_id','operation','text'}:raise ValueError('元素修改字段无效')
            old=catalog.get(action.get('element_id'))
            if not old or old['target']!=target:raise ValueError('目标元素不属于该模块')
            operation=action.get('operation')
            if operation not in ('replace','append','delete'):raise ValueError('元素修改方式无效')
            if operation=='delete':
                if 'text' in action:raise ValueError('删除元素不需要文字')
                edit={'deleted':True}
            else:
                text=validated(action)
                if old['type']=='original':
                    if operation=='append':text=old['text']+'\n\n'+text
                    edit={'text':text,'deleted':False}
                elif old['type']=='text':
                    edit={'text':old.get('text','')+'\n\n'+text if operation=='append' else text,'deleted':False}
                else:
                    edit=({'text':old.get('text','')+'\n\n'+text} if operation=='append' else {'title':text})|{'deleted':False}
            if old['type']=='original':change.setdefault('body_edits',{}).setdefault(old['id'],{}).update(edit)
            else:change['elements'][old['id']].update(edit)
            catalog[old['id']].update(edit)
        else:raise ValueError('不支持该报告修改动作')
        if element is not None:
            element.update(id=eid,comment_id=comment['id'],target=target)
            change.setdefault('elements',{})[eid]=element
            catalog[eid]=element
        applied+=1
    review['content']={key:change for key,change in content.items() if change}
    return {'gaps':gaps,'applied':applied,'calculations':calculations}


def process(report_id,user,comment_id,revision,connection_id,control):
    owner=str(user['user_id'])
    with ai._busy_lock:
        if owner in ai._busy or len(ai._busy)>=4:raise ValueError('已有报告修改正在处理，请等待或取消后重试')
        ai._busy.add(owner)
    try:
        doc,project,edits=snapshot(report_id,user);state=view(doc,edits)
        if state['revision']!=revision or state['stale']:raise ReviewConflict('报告已被修改或重新生成，请刷新后重试')
        if project.get('ai_report_notes_enabled') is not True:raise ValueError('请先开启本项目的AI批注处理')
        comment=next((c for c in state['comments'] if c['id']==comment_id),None)
        if not comment:raise ValueError('批注不存在')
        if comment.get('source')!=source(doc):raise ValueError('这条批注属于旧版报告，请在当前模块重新添加')
        if comment['status']=='done':return state
        control.activity('已读取批注与补充说明')
        display=copy.deepcopy(doc);nodes,_=review_tree(display,edits.get('review') or {})
        apply_structure_selection(display,nodes,(edits.get('review') or {}).get('content',{}))
        allowed={comment['target']}
        for module in state['modules']:
            if module['parent'] in allowed:allowed.add(module['key'])
        context={'comment':comment,'modules':[m for m in state['modules'] if m['key'] in allowed],
                 'current_report':render_module(comment['target'],nodes,(edits.get('review') or {}).get('content',{})),
                 'analysis_evidence':ai.compact(doc.get('science') or {}),
                 'facts':facts(doc,comment,state['comments']),
                 'elements':[e for e in element_catalog(nodes,(edits.get('review') or {}).get('content',{})).values() if e['target'] in allowed]}
        # Full provenance stays in server-bound facts; avoid repeating task settings per scalar in model input.
        context['facts']={fid:{**fact,'source':{k:v for k,v in fact['source'].items() if k not in ('incar_snapshot','kpoints_snapshot','parameter_sources')}}
                          for fid,fact in context['facts'].items()}
        from report_review_elements import structure_catalog
        context['structure_catalog']=structure_catalog(doc,context['facts'])
        refs=[(fid,f) for fid,f in context['facts'].items() if f.get('reference_kind') in ('O2','mu_O')]
        context['oxygen_references']=[{'fact_id':fid,'value_ev':f['value'],'reference_kind':f['reference_kind']}
                                      for fid,f in refs if f['source']['statement']==refs[-1][1]['source']['statement']]
        if len(json.dumps(context,ensure_ascii=False))>100000:raise ValueError('本报告内容过多，请缩小到具体模块处理')
        control.activity(f'已整理 {len(context["facts"])} 项报告数据，保留原图表与结构')
        control.activity('正在根据批注拟定局部修改')
        from topic_reports import FactCitationError
        messages=[{'role':'system','content':PROMPT},{'role':'user','content':json.dumps(context,ensure_ascii=False)}]
        for attempt in range(2):
            result,model=ai.service.readonly_json_completion(owner,connection_id,messages,control)
            control.activity('已收到修改方案，正在核对范围与数据引用')
            if not isinstance(result,dict) or set(result)!={'reply','status','actions'} or result['status'] not in ('done','blocked') or not isinstance(result['reply'],str) or not result['reply'].strip() or len(result['reply'])>400:raise ValueError('AI批注处理结果格式无效')
            if not isinstance(result['actions'],list) or len(result['actions'])>20:raise ValueError('一次最多处理20项报告修改')
            if result['status']=='done' and not result['actions']:raise ValueError('AI没有返回实际修改，批注仍待处理')
            control.check()
            oxygen_card=None
            oxygen=[a for a in result['actions'] if isinstance(a,dict) and a.get('kind')=='oxygen_release']
            if oxygen:
                from oxygen_step import comparison
                groups=oxygen[0].get('groups')
                request=' '.join([comment['text']]+[r['text'] for r in comment['replies'] if r['author']!='AI'])
                if (len(oxygen)!=1 or oxygen[0].get('target') not in allowed or
                        not re.search('O[2₂]|氧气',request,re.I) or not isinstance(groups,list)
                        or not 1<=len(groups)<=12 or not all(isinstance(g,str) for g in groups)):
                    raise ValueError('氧气参考需要用户明确指定及报告内的双态路径')
                control.activity('正在核对优化、频率与气体参考，计算配平自由能')
                oxygen_card=comparison(doc,project,groups)
                control.check()
            with store._notes_lock:
                current,project,current_edits=snapshot(report_id,user)
                if source(current)!=source(doc) or store.note_revision(current_edits)!=revision:raise ReviewConflict('生成期间报告已变化，修改未写入，请刷新后重试')
                if project.get('ai_report_notes_enabled') is not True:raise ValueError('AI批注处理已关闭，修改未写入')
                review=copy.deepcopy(edits['review'])
                try:
                    outcome=apply_actions(current,review,comment,result['actions'],control.activity,oxygen_card=oxygen_card)
                except FactCitationError as exc:
                    if attempt:raise
                    correction=str(exc)
                else:
                    if outcome['gaps']:
                        result['status']='blocked';result['reply']=outcome['gaps'][0]
                        if outcome['applied']:result['reply']='已保留能完成的修改。'+result['reply']
                    elif outcome['calculations'] and result['status']=='done':
                        result['reply']=f'已在指定模块添加计算卡片，包含 {outcome["calculations"]} 组结果、公式及能量来源。'
                    elif result['status']=='done':
                        result['reply']=f'已在指定模块完成 {outcome["applied"]} 项修改。'
                    review.setdefault('history',[]).append({'comment_id':comment_id,'created_at':now_iso(),'model':model,
                        'revision':revision,'citation_repaired':bool(attempt),'actions':copy.deepcopy(result['actions']),'before_content':copy.deepcopy(edits['review'].get('content',{}))})
                    saved=next(c for c in review['comments'] if c['id']==comment_id)
                    saved['status']=result['status'];saved['replies'].append({'text':result['reply'],'author':'AI','model':model,'created_at':now_iso()})
                    before=effective(current,current_edits)
                    after=effective(current,{**current_edits,'review':review})
                    hidden=store._remap_hidden_figures(before,after,current_edits['hidden_elements'])
                    control.activity('正在保存报告修改与处理结果')
                    control.check();store.save_review(report_id,rebase(current,review),revision,hidden_elements=hidden)
                    return view(current)
            control.check()
            control.activity('正在自动纠正数据引用，原报告尚未改动')
            messages.extend([{'role':'assistant','content':json.dumps(result,ensure_ascii=False)},
                             {'role':'user','content':'上一个方案未写入报告。校验错误：'+correction+'。请仅纠正数据引用并返回完整JSON方案；使用facts中对应的[[Fxx]]，不得删去用户要求的比较、编造来源或自行计算差值/倍数。'}])
    finally:
        with ai._busy_lock:ai._busy.discard(owner)
