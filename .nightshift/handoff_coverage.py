"""SPEC318 structural handoff map; never semantic or lifecycle acceptance.

The sole worker declaration lives in its existing committed run report. Candidate
and owner authority binding are parent additions to existing containment evidence;
no committed map must name its own containing commit or future approval hash.
"""
from __future__ import annotations
import ast
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from collections.abc import Mapping

FENCE = re.compile(r'^```nightshift-handoff-map\s*\n(.*?)^```\s*$',re.M|re.S)
ID = re.compile(r'(?:R|AC)[1-9][0-9]*\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')


class CoverageRefusal(ValueError):
    def __init__(self, reason, obligation=None):
        self.reason,self.obligation=reason,obligation
        super().__init__(reason+(':'+obligation if obligation else ''))


def require(condition, reason, obligation=None):
    if not condition:raise CoverageRefusal(reason,obligation)


def text(value):
    return type(value) is str and bool(value.strip()) and '\x00' not in value


def path(value):
    return text(value) and not any(ord(char)<32 or ord(char)==127 for char in value) and not PurePosixPath(value).is_absolute() and '..' not in PurePosixPath(value).parts and '\\' not in value and str(PurePosixPath(value))==value and value!='.'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()


def git(repository,*args):
    result=subprocess.run(['git','--no-optional-locks','-c','core.fsmonitor=false','-C',str(repository),*args],capture_output=True)
    require(result.returncode==0,'coverage_source_unavailable')
    return result.stdout


def blob(repository,revision,name):
    require(path(name),'coverage_check_path_invalid')
    info=git(repository,'ls-tree','-z',revision,'--',name).split(b'\0')[0]
    require(bool(info),'coverage_check_unknown')
    metadata,found=info.split(b'\t',1)
    mode,kind,sha=metadata.decode().split()
    require(kind=='blob' and mode in {'100644','100755'} and found.decode()==name,'coverage_check_not_regular')
    data=git(repository,'show',revision+':'+name)
    require(len(data)<=8*1024*1024,'coverage_source_too_large')
    return data,mode


def obligations(source):
    """Current section-scoped R/AC paragraphs; reject duplicate identifiers."""
    result={};section=None;current=None
    for line in source.splitlines():
        if line.startswith('## '):
            section=line.strip();current=None;continue
        if section not in {'## Requirements','## Acceptance Criteria'}:continue
        match=re.match(r'^\s*-\s*\[[ xX]\]\s*(?:\*\*)?((?:R|AC)[1-9][0-9]*)\b(.*)',line)
        if match:
            key=match[1];require(key not in result,'coverage_duplicate_obligation',key)
            require(key.startswith('AC')==(section=='## Acceptance Criteria'),'coverage_obligation_section',key)
            result[key]=' '.join(match[2].replace('**','').lstrip(' :').split());current=key
        elif current is not None and line.startswith('  ') and line.strip():result[current]+=' '+' '.join(line.split())
        else:current=None
    require(all(text(value) for value in result.values()),'coverage_blank_contract')
    return result


def declaration(report):
    matches=FENCE.findall(report)
    require(len(matches)==1,'coverage_map_missing' if not matches else 'coverage_map_duplicate')
    def pairs(items):
        value={}
        for key,item in items:
            require(key not in value,'coverage_duplicate_json_key');value[key]=item
        return value
    try:return json.loads(matches[0],object_pairs_hook=pairs)
    except json.JSONDecodeError as error:raise CoverageRefusal('coverage_map_json_invalid') from error


def resolve_check(repository,candidate,check,*,obligation,statement):
    require(isinstance(check,dict) and set(check)=={'kind','path','selector','intended_behavior'},'coverage_check_shape',obligation)
    behavior=check['intended_behavior']
    require(text(behavior),'coverage_behavior_blank',obligation)
    normalized=lambda value:' '.join(re.findall(r'\w+',value.casefold()))
    require(normalized(behavior) not in {normalized(statement),normalized(obligation),normalized(obligation)+' '+normalized(statement)},'coverage_obligation_echo',obligation)
    kind,name,selector=check['kind'],check['path'],check['selector']
    require(type(kind) is str and kind in {'python','script','tla'},'coverage_check_kind_unknown',obligation)
    require(path(name) and text(selector),'coverage_check_identity_blank',obligation)
    data,mode=blob(repository,candidate,name)
    try:source=data.decode('utf-8')
    except UnicodeError as error:raise CoverageRefusal('coverage_check_source_invalid',obligation) from error
    extra={}
    if kind=='python':
        require(name.endswith('.py'),'coverage_python_identity_invalid',obligation)
        try:tree=ast.parse(source)
        except SyntaxError as error:raise CoverageRefusal('coverage_python_source_invalid',obligation) from error
        nodes=[tree]
        for part in selector.split('::'):
            require(re.fullmatch(r'[A-Za-z_]\w*',part) is not None,'coverage_python_identity_invalid',obligation)
            nodes=[child for node in nodes for child in getattr(node,'body',[]) if isinstance(child,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)) and child.name==part]
            require(len(nodes)==1,'coverage_check_unknown',obligation)
        require(isinstance(nodes[0],(ast.FunctionDef,ast.AsyncFunctionDef)) and nodes[0].name.startswith(('test','check')),'coverage_check_not_callable',obligation)
        extra={'line':nodes[0].lineno,'end_line':nodes[0].end_lineno}
    elif kind=='script':
        require(selector=='whole-file' and mode=='100755' and source.startswith('#!'),'coverage_script_identity_invalid',obligation)
    else:
        # cfg::Operator resolves both actual checked config and actual TLA source.
        parts=selector.split('::');require(len(parts)==2 and path(parts[0]) and re.fullmatch(r'[A-Za-z_]\w*',parts[1]),'coverage_tla_identity_invalid',obligation)
        cfg,_=blob(repository,candidate,parts[0]);operator=parts[1]
        require(name.endswith('.tla') and re.search(r'^'+re.escape(operator)+r'\s*(?:\([^\n]*\))?\s*==',source,re.M),'coverage_check_unknown',obligation)
        tokens=re.sub(r'\\\*[^\n]*','',cfg.decode()).split()
        checked=set();active=False
        keywords={'SPECIFICATION','INIT','NEXT','CONSTANT','CONSTANTS','CONSTRAINT','CONSTRAINTS','SYMMETRY','CHECK_DEADLOCK','VIEW','ALIAS'}
        for token in tokens:
            if token in {'INVARIANT','INVARIANTS','PROPERTY','PROPERTIES'}:active=True
            elif token in keywords:active=False
            elif active:checked.add(token)
        require(operator in checked,'coverage_tla_not_checked',obligation)
        extra={'cfg_path':parts[0],'cfg_sha256':hashlib.sha256(cfg).hexdigest()}
    return {'kind':kind,'path':name,'selector':selector,'source_sha256':hashlib.sha256(data).hexdigest(),
            'intended_behavior':behavior,**extra}


def owner_route(root,reference,*,candidate,current,affected,obligation=None,evidence=None):
    """Reuse indexed original human evidence-method authority; no worker approval."""
    require(root is not None and isinstance(reference,Mapping),'coverage_owner_authority_missing',obligation)
    from verification_economics import indexed_owner_authority
    try:authority=indexed_owner_authority(Path(root),reference)
    except (ValueError,OSError) as error:raise CoverageRefusal('coverage_owner_authority_invalid',obligation) from error
    require(authority.get('action')=='evidence_method_amendment' and authority.get('candidate')==candidate
            and authority.get('accepted_requirements')==current and authority.get('affected_obligations')==sorted(affected)
            and text(authority.get('instruction')) and str(authority.get('authorized_by','')).startswith('human:'),
            'coverage_owner_authority_mismatch',obligation)
    if obligation is not None:
        methods=authority.get('evidence_methods')
        require(isinstance(methods,Mapping) and methods.get(obligation)==evidence,'coverage_owner_method_mismatch',obligation)
    return {'reference':dict(reference),'authority_sha256':digest(authority)}


def find_spec(repository,candidate,spec_id,spec_path):
    if spec_path is not None:
        require(path(spec_path),'coverage_spec_path_invalid');return spec_path
    import yaml
    matches=[]
    for raw in git(repository,'ls-tree','-r','--name-only',candidate).decode().splitlines():
        if re.match(r'^(?:canonical/|\.nightshift/)?specs/[^/]+\.md$',raw) and not PurePosixPath(raw).name.startswith('_'):
            source=blob(repository,candidate,raw)[0].decode()
            if source.startswith('---\n'):
                try:front=yaml.safe_load(source.split('---',2)[1])
                except yaml.YAMLError:continue
                if isinstance(front,dict) and front.get('id')==spec_id:matches.append(raw)
    require(len(matches)<=1,'coverage_spec_ambiguous')
    return matches[0] if matches else None


def capture(repository,*,candidate,spec_id,spec_path,report_paths,current_ref=None,authority_root=None,authorities=None,current_text=None):
    """Resolve every current obligation before dispatch. Git reads only, no checks run."""
    candidate=git(repository,'rev-parse','--verify',candidate+'^{commit}').decode().strip()
    selected=find_spec(repository,candidate,spec_id,spec_path)
    if selected is None and current_ref is not None:
        reference=subprocess.run(['git','-C',str(repository),'rev-parse','--verify',current_ref+'^{commit}'],capture_output=True)
        if reference.returncode==0:selected=find_spec(repository,current_ref,spec_id,None)
    if selected is None:return None
    source=blob(repository,candidate,selected)[0].decode();candidate_contract=obligations(source)
    if current_text is None and current_ref is not None:
        found=subprocess.run(['git','-C',str(repository),'cat-file','-e',current_ref+':'+selected],capture_output=True)
        if found.returncode==0:current_text=blob(repository,current_ref,selected)[0].decode()
    current=obligations(current_text) if current_text is not None else candidate_contract
    if not current:return None
    require(any(key.startswith('R') for key in current) and any(key.startswith('AC') for key in current),'coverage_contract_incomplete')
    mappings=[]
    for name in report_paths:
        data,_=blob(repository,candidate,name)
        try:body=data.decode()
        except UnicodeError:continue
        if FENCE.search(body):mappings.append((name,data,declaration(body)))
    require(len(mappings)==1,'coverage_map_missing' if not mappings else 'coverage_map_duplicate')
    report_name,report_bytes,value=mappings[0]
    require(isinstance(value,dict) and set(value)=={'schema_version','spec_id','contract_sha256','rows'},'coverage_map_shape')
    require(type(value['schema_version']) is int and value['schema_version']==1,'coverage_map_schema')
    require(value['spec_id']==spec_id and value['contract_sha256']==digest(current),'coverage_contract_stale')
    require(authorities is None or isinstance(authorities,Mapping),'coverage_authorities_invalid')
    authorities=dict(authorities or {});require(set(authorities)<=set(current)|{'contract'},'coverage_authority_unknown')
    changed={key for key in set(current)|set(candidate_contract) if current.get(key)!=candidate_contract.get(key)}
    contract_authority=owner_route(authority_root,authorities.get('contract'),candidate=candidate,current=current,affected=changed) if changed else None
    require(changed or 'contract' not in authorities,'coverage_unexpected_contract_authority')
    rows=value['rows'];require(type(rows) is list and len(rows)<=512,'coverage_rows_invalid')
    seen=set();resolved=[];owner_ids={}
    for row in rows:
        require(isinstance(row,dict) and set(row)=={'id','checks'},'coverage_row_shape')
        key=row['id'];require(type(key) is str and ID.fullmatch(key),'coverage_obligation_unknown')
        require(key not in seen,'coverage_duplicate_obligation',key);seen.add(key)
        require(key in current,'coverage_obligation_unknown',key)
        checks=row['checks'];require(type(checks) is list and 0<len(checks)<=64,'coverage_checks_missing',key)
        identities=set();targets=[]
        for check in checks:
            if isinstance(check,dict) and check.get('kind')=='owner-evidence':
                require(set(check)=={'kind','evidence','intended_behavior'} and text(check['intended_behavior']),'coverage_owner_method_invalid',key)
                require(' '.join(re.findall(r'\w+',check['intended_behavior'].casefold())) not in {' '.join(re.findall(r'\w+',current[key].casefold())),key.casefold()},'coverage_obligation_echo',key)
                evidence=check['evidence'];require(isinstance(evidence,dict) and set(evidence)=={'path','sha256'} and path(evidence['path']),'coverage_owner_evidence_invalid',key)
                data,_=blob(repository,candidate,evidence['path']);require(hashlib.sha256(data).hexdigest()==evidence['sha256'],'coverage_owner_evidence_changed',key)
                # All obligations sharing the same original instruction must
                # exactly match that instruction's declared affected set.
                reference=authorities.get(key);require(reference is not None,'coverage_owner_authority_missing',key)
                owner_ids.setdefault(digest(reference),[]).append(key)
                target={'kind':'owner-evidence','evidence':evidence,'intended_behavior':check['intended_behavior'],'authority_reference':reference}
            else:target=resolve_check(repository,candidate,check,obligation=key,statement=current[key])
            identity=digest({k:v for k,v in target.items() if k!='intended_behavior'})
            require(identity not in identities,'coverage_duplicate_check',key);identities.add(identity);targets.append(target)
        resolved.append({'id':key,'checks':targets})
    missing=set(current)-seen
    require(not missing,'coverage_obligation_missing',sorted(missing)[0] if missing else None)
    for row in resolved:
        for check in row['checks']:
            if check['kind']=='owner-evidence':
                reference=check['authority_reference']
                check['authority']=owner_route(authority_root,reference,candidate=candidate,current=current,
                    affected=set(owner_ids[digest(reference)]),obligation=row['id'],evidence={k:v for k,v in check.items() if k in {'kind','evidence','intended_behavior'}})
    used={row['id'] for row in resolved if any(check['kind']=='owner-evidence' for check in row['checks'])}
    require(set(authorities)-{'contract'}==used,'coverage_unexpected_owner_authority')
    from verification_report import candidate_revision_digest
    return {'schema_version':1,'spec_id':spec_id,'spec_path':selected,'candidate_revision_digest':candidate_revision_digest(candidate),
            'contract_sha256':digest(current),'contract':current,'report':{'path':report_name,'sha256':hashlib.sha256(report_bytes).hexdigest()},
            'declaration_sha256':digest(value),'rows':resolved,'contract_authority':contract_authority,
            'authority_references':authorities,'structural_only':True}


def public_projection(record):
    """Withhold worker behavior prose, report/conclusion paths and parent authority."""
    if record is None:return None
    return {'schema_version':1,'binding_sha256':digest(record),'contract_sha256':record['contract_sha256'],
            'structural_only':True,'rows':[{'id':row['id'],'checks':[
                {'kind':check['kind'],**({key:check[key] for key in ('path','selector','source_sha256')} if check['kind']!='owner-evidence' else {'parent_owned_evidence':True})}
                for check in row['checks']]} for row in record['rows']]}


def validate_bound(record,repository,*,candidate,spec_id,current_text=None,current_ref=None,authority_root=None):
    require(isinstance(record,dict),'coverage_binding_missing')
    observed=capture(repository,candidate=candidate,spec_id=spec_id,spec_path=record.get('spec_path'),
        report_paths=[record.get('report',{}).get('path')],current_text=current_text,current_ref=current_ref,
        authority_root=authority_root,authorities=record.get('authority_references'))
    require(observed==record,'coverage_binding_changed')
    return observed


def validate_projection(record,repository,revision):
    """Every mapped runnable check must survive the assigned sanitized head."""
    if record is None:return
    for row in record['rows']:
        for check in row['checks']:
            if check['kind']=='owner-evidence':continue
            data,_=blob(repository,revision,check['path'])
            require(hashlib.sha256(data).hexdigest()==check['source_sha256'],'coverage_check_projection_changed',row['id'])
            if check['kind']=='tla':
                data,_=blob(repository,revision,check['cfg_path'])
                require(hashlib.sha256(data).hexdigest()==check['cfg_sha256'],'coverage_check_projection_changed',row['id'])
