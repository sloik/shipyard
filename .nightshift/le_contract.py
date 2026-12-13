"""SPEC312 bounded LE/style contracts; declarations never prove execution."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess

ITEM=re.compile(r'^\s*-\s*\[([ xX])\]\s*(?:\*\*)?(LE[1-9][0-9]*):(?:\*\*)?\s*(.*)$')
HISTORICAL_ITEM=re.compile(r'^\s*- \[([ xX])\]\s+\*\*(LE[1-9][0-9]*):\*\*(.*)$')
REF=re.compile(r'\((evidence|prove-receipt):\s*`?([^\s`()]+)`?\s*\)')
CHECK=re.compile(r'\(covered-by:\s*([^()]+)\)|\bcovered-by\s+([^;\n()]+)')
OWNER=re.compile(r'\bowner step:\s*([^;\n()]+)',re.I)
ACTION=re.compile(r'\baction:\s*([^;\n]+);\s*outcome:\s*([^;\n]+)',re.I)
MAX_ITEMS=1024
MAX_ITEM_BYTES=16384


class LERefusal(ValueError):pass


@dataclass(frozen=True)
class LiveItem:
    id:str
    checked:bool
    text:str
    bold:bool
    line:int


def parse(body:str,*,historical=False)->tuple[list[LiveItem],list[str]]:
    rows=[];errors=[];section=False;fenced=False;current=None;buffer=[]
    def flush():
        nonlocal current,buffer
        if current:
            label,checked,bold,line=current;value=' '.join(buffer)
            if len(value.encode())>MAX_ITEM_BYTES:errors.append(f'live-item-format: {label} exceeds bounded item size')
            rows.append(LiveItem(label,checked,value,bold,line))
        current=None;buffer=[]
    for number,line in enumerate(body.splitlines(),1):
        if not historical and line.lstrip().startswith('```'):
            if section:flush()
            fenced=not fenced;continue
        if fenced:continue
        if line.startswith('## '):flush();section=line.strip()=='## Live Execution Checklist';continue
        if not section:continue
        match=(HISTORICAL_ITEM if historical else ITEM).match(line)
        if match:
            flush();current=(match[2],match[1].lower()=='x','**'+match[2]+':' in line,number);buffer=[match[3]]
        elif re.match(r'^\s*-\s*\[[^\]]*\]',line):
            flush();errors.append(f'live-item-format: line {number} needs one stable LE<number>: identifier')
        elif current and line.strip() and line[:1].isspace():buffer.append(line.strip())
        else:flush()
    flush()
    seen=set()
    for row in rows:
        if row.id in seen:errors.append(f'live-item-format: duplicate {row.id}')
        seen.add(row.id)
    if len(rows)>MAX_ITEMS:errors.append('live-item-format: bounded item count exceeded')
    return rows,errors


def form(item:LiveItem)->str|None:
    value=REF.sub('',item.text).strip()
    match=ACTION.search(value)
    if match and all(part.strip() and part.strip() not in {'<action>','<outcome>'} for part in match.groups()):return 'action-outcome'
    match=CHECK.search(value)
    if match:
        checks=(match[1] or match[2]).strip()
        names=[name.strip().strip('`') for name in checks.split(',')]
        if names and all(re.fullmatch(r'[A-Za-z0-9_./:*+@-]+',name) and name not in {'tests','checks','TBD','TODO','unknown','<tests>'} for name in names):return 'covered-by'
    match=OWNER.search(value)
    if match and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.:@ /-]{0,127}',match[1].strip()) and match[1].strip().lower() not in {'owner','someone','tbd','todo','<who>'}:return 'owner-step'
    return None


def items_tuple(body:str,*,historical=False):
    rows,_=parse(body,historical=historical)
    if historical:rows=[row for row in rows if row.bold]
    checked={row.id for row in rows if row.checked};unchecked={row.id for row in rows if not row.checked}
    refs={}
    for row in rows:
        if row.checked:
            match=REF.search(row.text);refs[row.id]=match[2] if match else None
    return checked,unchecked,refs


def severity(status:str,*,unchanged=False,promotion=False)->str:
    if status=='done':return 'historical'
    if status=='draft':return 'warning'
    if unchanged and not promotion and status in {'in_progress','blocked'}:return 'historical'
    return 'error' if status in {'planned','ready','in_progress','blocked'} else 'warning'


def scope_style(fm:dict,body:str,*,previous_scope=None)->list[str]:
    """Raw style only; BUG304 normalization/matching semantics remain unchanged."""
    if fm.get('status')=='done':return []
    from validate_specs import scope_amendment_cells
    from scope_guard import normalize_scope_amendment_path,amendment_path_matches_write
    scope=fm.get('scope') if isinstance(fm.get('scope'),dict) else {};errors=[]
    for cells in scope_amendment_cells(body):
        if len(cells)!=5:errors.append('scope-amendment-style: expected exactly five table cells');continue
        raw=cells[1]
        if not raw or re.search(r'[`\s,;{}\"\']',raw):errors.append(f'scope-amendment-style: one bare glob required: {raw!r}');continue
        try:normalized=normalize_scope_amendment_path(raw)
        except ValueError:errors.append(f'scope-amendment-style: malformed glob: {raw!r}');continue
        deny_removal=bool(re.search(r'\bdeny\b.*\b(?:remov|drop)|\b(?:remov|drop).*\bdeny\b',cells[2],re.I))
        field='deny' if deny_removal else 'write';declared=scope.get(field,[])
        if deny_removal and isinstance(previous_scope,dict) and isinstance(previous_scope.get('deny'),list):
            declared=list(declared) if isinstance(declared,list) else []
            declared += previous_scope['deny']
        if not isinstance(declared,list) or normalized not in declared:
            errors.append(f'scope-amendment-style: {raw!r} must also be an exact scope.{field} entry')
        # Shared matching still supplies parity for literal/glob authorization;
        # a style-valid declaration never replaces runtime date/deny/approval gates.
        elif not amendment_path_matches_write(normalized,declared):errors.append(f'scope-amendment-style: unmatched {raw!r}')
    return errors


def findings(fm:dict,body:str,*,baseline_body=None,baseline_status=None,baseline_frontmatter=None,promotion=False)->list[str]:
    if fm.get('status')=='done':return []
    rows,errors=parse(body)
    applies=(fm.get('real_use_evidence') or {}).get('policy')=='required_before_done' if isinstance(fm.get('real_use_evidence'),dict) else False
    if not applies:errors=[]
    elif applies:errors += [f'live-item-format: {row.id} needs action: ...; outcome: ..., covered-by <named checks>, or owner step: <named actor>' for row in rows if form(row) is None]
    level=severity(str(fm.get('status','')),unchanged=baseline_body==body and baseline_status==fm.get('status'),promotion=promotion)
    rendered=[] if level=='historical' else [('WARNING: ' if level=='warning' else '')+error for error in errors]
    # Style errors are errors for every current non-Done amendment, including Draft.
    return rendered+scope_style(fm,body,previous_scope=baseline_frontmatter.get('scope') if isinstance(baseline_frontmatter,dict) else None)


def completeness(fm:dict,body:str,*,historical=False)->list[str]:
    if not isinstance(fm.get('real_use_evidence'),dict) or fm['real_use_evidence'].get('policy')!='required_before_done':return []
    rows,errors=parse(body,historical=historical)
    if historical:rows=[row for row in rows if row.bold];errors=[]
    pending=sorted({row.id for row in rows if not row.checked})
    if pending:errors.append("status is 'done' but real_use_evidence requires completed live execution: "+', '.join(pending))
    return errors


def _split(source):
    import yaml
    match=re.match(r'\A---\s*\n(.*?)\n---(?:\n|$)(.*)\Z',source,re.S)
    if not match:raise LERefusal('live-execution-contract-unreadable')
    try:fm=yaml.safe_load(match[1])
    except yaml.YAMLError as error:raise LERefusal('live-execution-contract-unreadable') from error
    if not isinstance(fm,dict):raise LERefusal('live-execution-contract-unreadable')
    return fm,match[2]


def capture(repository:Path,*,candidate:str,spec_path:str,current_text=None,current_ref=None):
    """Parent pre-integration observation only; never ticks or waives an item."""
    from handoff_coverage import blob,digest
    from verification_report import candidate_revision_digest
    source=blob(repository,candidate,spec_path)[0].decode();fm,body=_split(source)
    if current_text is None and current_ref:
        found=subprocess.run(['git','-C',str(repository),'show',current_ref+':'+spec_path],capture_output=True)
        if found.returncode==0:current_text=found.stdout.decode()
    current_fm,current_body=_split(current_text) if current_text is not None else (fm,body)
    policy=lambda front:(front.get('real_use_evidence') or {}).get('policy') if isinstance(front.get('real_use_evidence'),dict) else None
    if policy(current_fm)!=policy(fm):raise LERefusal('live-execution-policy-drift')
    if policy(fm)!='required_before_done':return None
    rows,errors=parse(body);current_rows,current_errors=parse(current_body)
    def contract(values):return [{'id':row.id,'text':' '.join(REF.sub('',row.text).split())} for row in values]
    if errors or current_errors:raise LERefusal('; '.join(errors+current_errors))
    if contract(rows)!=contract(current_rows):raise LERefusal('live-execution-contract-stale')
    failures=completeness(fm,body)
    if failures:raise LERefusal('real-use-evidence-live-execution-incomplete: '+'; '.join(failures))
    return {'schema_version':1,'candidate_revision_digest':candidate_revision_digest(candidate),
        'spec_path':spec_path,'contract_sha256':digest(contract(rows)),'checked_ids':sorted(row.id for row in rows),
        'references':items_tuple(body)[2],'completion_only':True}


def validate_original(record,repository,*,candidate,current_text=None,current_ref=None):
    if not isinstance(record,dict):raise LERefusal('live-execution-binding-missing')
    observed=capture(repository,candidate=candidate,spec_path=record['spec_path'],current_text=current_text,current_ref=current_ref)
    if observed!=record:raise LERefusal('live-execution-binding-stale')
    return observed
