"""SPEC288 output-only recurring-finding proposals and bounded adherence probes.

No lifecycle/owner acceptance/256 queue/destination writes. Proposal data cannot
select commands, imports, callbacks or reviewer capabilities. Literal-probe
semantic fidelity and original parent control are explicit external assumptions.
"""
from __future__ import annotations
import sys
if __name__=='__main__':sys.dont_write_bytecode=True
import argparse
from contextlib import contextmanager
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import stat

import findings_ledger as ledger

MAX_LEDGER=16*1024*1024
MAX_INPUT=1024*1024
MAX_CASE=256*1024
MAX_PROPOSALS=128
ENGINE='literal-presence-v1'
TARGET_KINDS=frozenset({'prose','lint','validator'})
UNSAFE=re.compile(r'[A-Za-z][A-Za-z0-9+.-]*://\S+|(?:[A-Za-z]:[\\/]|/)[^\s,;<>]+|\b(?:sk-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]+|\b(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+',re.I)


class SourceFixError(ValueError):
    """Closed refusal code only; never include source text/private paths."""


def require(condition,code):
    if not condition:raise SourceFixError(code)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


_ENGINE_SOURCE_SHA256=sha(Path(__file__).read_bytes())


def pairs(items):
    result={}
    for key,value in items:
        require(key not in result,'duplicate_json_key')
        result[key]=value
    return result


def clean_text(value,limit):
    require(isinstance(value,str) and bool(value.strip()) and len(value)<=limit,'proposal_text_invalid')
    require(not any(ord(char)<32 and char not in '\n\t' for char in value),'proposal_text_control')
    cleaned=UNSAFE.sub('[redacted]',value)
    return cleaned,cleaned!=value


def relative(value):
    require(isinstance(value,str) and bool(value) and len(value)<=240,'source_path_invalid')
    path=Path(value)
    require(not path.is_absolute() and '..' not in path.parts and '\\' not in value and ':' not in value
        and not any(ord(char)<32 for char in value) and all(part not in {'','.'} and not UNSAFE.search(part) for part in value.split('/')),'source_path_invalid')
    return path


def source_identity(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def project_bytes(root,value,*,maximum=MAX_CASE):
    """Read regular project bytes through a no-follow descriptor walk."""
    path=relative(value);root=Path(root).resolve()
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    directory=os.open(root,flags)
    try:
        for name in path.parts[:-1]:
            child=os.open(name,flags,dir_fd=directory);os.close(directory);directory=child
        fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        with os.fdopen(fd,'rb') as handle:
            before=os.fstat(handle.fileno())
            require(stat.S_ISREG(before.st_mode) and 0<before.st_size<=maximum,'source_size_invalid')
            raw=handle.read(maximum+1);after=os.fstat(handle.fileno())
            require(source_identity(before)==source_identity(after) and len(raw)==before.st_size,'source_changed')
        current=os.stat(path.name,dir_fd=directory,follow_symlinks=False)
        require(stat.S_ISREG(current.st_mode) and source_identity(current)==source_identity(before),'source_changed')
    finally:
        os.close(directory)
    return raw


def bounded_source(root,reference,*,maximum=MAX_CASE):
    """Exact source bytes, no traversal/symlink race or changed digest."""
    require(isinstance(reference,dict) and set(reference)=={'path','sha256'},'source_reference_invalid')
    require(isinstance(reference['sha256'],str) and re.fullmatch(r'[0-9a-f]{64}',reference['sha256']),'source_digest_invalid')
    raw=project_bytes(root,reference['path'],maximum=maximum)
    require(sha(raw)==reference['sha256'],'source_changed')
    return raw


def ledger_snapshot(path):
    """One nonblocking shared-lock snapshot; sole284 decoder/fold semantics."""
    fd=None
    try:
        try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except FileNotFoundError:raise SourceFixError('ledger_missing') from None
        before=os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_size<=MAX_LEDGER,'ledger_size_invalid')
        fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        raw=os.pread(fd,MAX_LEDGER+1,0)
        require(len(raw)==before.st_size and source_identity(os.fstat(fd))==source_identity(before),'ledger_changed')
        current=Path(path).stat(follow_symlinks=False)
        require(stat.S_ISREG(current.st_mode) and source_identity(current)==source_identity(before),'ledger_changed')
        rows=ledger._decode(raw.decode('utf-8'))
        return {'sha256':sha(raw),'rows':rows,'observation':'recorded_finding_events_only'}
    except SourceFixError:raise
    except (ledger.FindingsError,OSError,UnicodeError,TypeError):
        raise SourceFixError('ledger_invalid_or_unavailable') from None
    finally:
        if fd is not None:os.close(fd)


def threshold_value(value):
    require(type(value) is int and 1<=value<=1000000,'threshold_invalid')
    return value


def class_identity(value):
    # This is a class identity, never a session/actor/head identity or truncation.
    return 'class-'+sha(value.encode('utf-8'))


def recurrence(rows,*,threshold=3):
    threshold_value(threshold)
    # Reuse the sole ledger decoder/fold contract even for in-memory callers.
    validated=[ledger.validate_record(row) for row in rows]
    ledger._fold(validated)
    classes={}
    for row in validated:
        if row['event']=='finding':classes.setdefault(row['class'],set()).add(row['spec'])
    result=[]
    for name,specs in sorted(classes.items()):
        if len(specs)>=threshold:
            require(all(re.fullmatch(r'(?:SPEC|BUG|NFR|QUESTIONS|EVAL)-[A-Za-z0-9][A-Za-z0-9_.:-]{0,239}',spec) for spec in specs),'evidence_spec_not_public_identifier')
            result.append({'class_id':class_identity(name),'evidence_specs':sorted(specs),'distinct_specs':len(specs),'threshold':threshold})
    return sorted(result,key=lambda row:row['class_id'])


def normalize_proposal(raw):
    allowed={'class_id','rule_id','rule_version','rule_source','proposed_rule','removes','lintable','targets','adherence'}
    require(isinstance(raw,dict) and set(raw)==allowed,'proposal_schema_invalid')
    require(isinstance(raw['class_id'],str) and re.fullmatch(r'class-[0-9a-f]{64}',raw['class_id']),'class_id_invalid')
    for key in ('rule_id','rule_version'):
        require(isinstance(raw[key],str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}',raw[key]),'rule_identity_invalid')
    proposed,redacted_rule=clean_text(raw['proposed_rule'],2000)
    removes,redacted_removes=clean_text(raw['removes'],1000)
    require(type(raw['lintable']) is bool,'lintability_required')
    require(isinstance(raw['targets'],list) and 1<=len(raw['targets'])<=16,'proposal_targets_invalid')
    targets=[]
    for target in raw['targets']:
        require(isinstance(target,dict) and set(target)=={'kind','path'} and isinstance(target['kind'],str) and target['kind'] in TARGET_KINDS,'proposal_target_invalid')
        relative(target['path']);targets.append(dict(target))
    require(len({(x['kind'],x['path']) for x in targets})==len(targets),'proposal_target_duplicate')
    kinds={x['kind'] for x in targets};adds_prose='prose' in kinds
    require(not raw['lintable'] or bool(kinds & {'lint','validator'}),'lintable_requires_lint_or_validator')
    # Prose eligibility requires both independently bound positive/clean cases.
    adherence=raw['adherence']
    if adds_prose:
        require(isinstance(adherence,dict) and set(adherence)=={'violating','clean'},'adherence_pair_required')
        require(isinstance(adherence['violating'],dict) and isinstance(adherence['clean'],dict),'adherence_pair_invalid')
        require(adherence['violating'].get('path')!=adherence['clean'].get('path'),'adherence_pair_not_independent')
    else:
        require(adherence is None,'unexpected_adherence_pair')
    return {**raw,'proposed_rule':proposed,'removes':removes,'targets':targets,'adds_prose':adds_prose,
        'redacted':redacted_rule or redacted_removes,'rule_binding':digest({key:raw[key] for key in ('rule_id','rule_version','rule_source','proposed_rule')})}


def parent_profile(root,reference):
    """Original indexed parent context, separately supplied by the parent.

    Parent actor/control is an explicit external provenance assumption. An actor
    string alone does not authenticate a parent, and this is no owner approval.
    Observations are computed below, never accepted from that context/proposal.
    """
    require(isinstance(reference,dict) and set(reference)=={'path','sha256'},'parent_profile_unavailable')
    import spec_artifacts
    raw=bounded_source(root,reference,maximum=MAX_INPUT)
    original=json.loads(raw,object_pairs_hook=pairs)
    require(isinstance(original,dict),'parent_profile_schema_invalid')
    members=relative(reference['path']).parts
    require(len(members)>=4 and members[-2]=='artifacts','parent_profile_not_indexed')
    try:
        indexed=spec_artifacts.read_indexed_artifact(Path(root).joinpath(*members[:-3]),members[-3],'artifacts/'+members[-1])
    except spec_artifacts.ArtifactError:
        raise SourceFixError('parent_profile_unavailable') from None
    require(indexed['content'].encode('utf-8')==raw and original.get('spec_id')==members[-3]
        and original.get('type') in {'context','decision'},'parent_profile_index_mismatch')
    require(isinstance(original.get('actor'),str) and original['actor'].startswith(('parent:','coordinator:')),'parent_profile_provenance_invalid')
    profile=original.get('source_fix_probe')
    require(isinstance(profile,dict),'parent_profile_schema_invalid')
    require(set(profile)=={'schema_version','engine','rule_binding','fixtures','mode','literal'},'parent_profile_schema_invalid')
    require(type(profile['schema_version']) is int and profile['schema_version']==1,'parent_profile_schema_invalid')
    require(profile['engine']==ENGINE,'reviewer_mode_unsupported')
    require(profile['mode'] in {'contains','missing'} and isinstance(profile['literal'],str) and 1<=len(profile['literal'])<=256,'parent_profile_probe_invalid')
    require(isinstance(profile['rule_binding'],str) and re.fullmatch(r'[0-9a-f]{64}',profile['rule_binding']),'parent_profile_binding_invalid')
    return profile


def literal_flag(raw,profile):
    """Closed actual read-only probe; no regex/eval/import/process capability."""
    text=raw.decode('utf-8')
    contains=profile['literal'] in text
    return contains if profile['mode']=='contains' else not contains


def adherence_decision(current,violating,clean):
    return current is True and violating is True and clean is False


def capture_adherence(root,proposal,profile_reference):
    require(sha(Path(__file__).read_bytes())==_ENGINE_SOURCE_SHA256,'probe_source_changed')
    profile=parent_profile(root,profile_reference)
    require(profile['rule_binding']==proposal['rule_binding'],'parent_profile_rule_mismatch')
    require(profile['fixtures']==proposal['adherence'],'parent_profile_fixture_mismatch')
    rule=bounded_source(root,proposal['rule_source'])
    # Source contains the exact candidate rule, rather than an unrelated file
    # offered merely to satisfy a path/hash-shaped requirement.
    require(rule.decode('utf-8').strip()==proposal['proposed_rule'].strip(),'rule_source_disconnected')
    pair=proposal['adherence'];require(proposal['adds_prose'] and pair is not None,'adherence_pair_required')
    violating=bounded_source(root,pair['violating']);clean=bounded_source(root,pair['clean'])
    require(violating!=clean,'adherence_pair_not_independent')
    observed_bad=literal_flag(violating,profile);observed_clean=literal_flag(clean,profile)
    require(type(observed_bad) is bool and type(observed_clean) is bool,'adherence_observation_unknown')
    # Fresh reads re-establish the exact pinned source/profile after both probes.
    require(rule==bounded_source(root,proposal['rule_source']) and violating==bounded_source(root,pair['violating'])
        and clean==bounded_source(root,pair['clean']) and profile==parent_profile(root,profile_reference)
        and sha(Path(__file__).read_bytes())==_ENGINE_SOURCE_SHA256,'adherence_sources_changed')
    receipt={'schema_version':1,'engine':ENGINE,'engine_sha256':_ENGINE_SOURCE_SHA256,
        'rule_binding':proposal['rule_binding'],'profile_sha256':profile_reference['sha256'],
        'rule_sha256':proposal['rule_source']['sha256'],'violating_sha256':sha(violating),'clean_sha256':sha(clean),
        'violating_flagged':observed_bad,'clean_flagged':observed_clean,'current':True,
        'semantic_fidelity':'independent_review_assumption','semantic_validation':'not_established','parent_provenance':'external_control_assumption',
        'owner_acceptance':False}
    return receipt


def eligibility(root,raw,*,profile_reference=None):
    """Eligibility for owner review, never approval or lifecycle acceptance."""
    try:
        proposal=normalize_proposal(raw)
        require(not proposal['redacted'],'proposal_redacted_requires_review')
        rule=bounded_source(root,proposal['rule_source'])
        require(rule.decode('utf-8').strip()==proposal['proposed_rule'].strip(),'rule_source_disconnected')
        receipt=None
        if proposal['adds_prose']:
            require(profile_reference is not None,'parent_profile_unavailable')
            receipt=capture_adherence(root,proposal,profile_reference)
            require(adherence_decision(receipt['current'],receipt['violating_flagged'],receipt['clean_flagged']),'adherence_pair_failed')
        return {'eligible':True,'reason':'eligible_for_owner_review_only','proposal':proposal,'adherence_receipt':receipt}
    except SourceFixError as error:
        return {'eligible':False,'reason':str(error),'proposal':None,'adherence_receipt':None}
    except (OSError,ValueError,UnicodeError,KeyError,TypeError):
        return {'eligible':False,'reason':'source_or_parent_observation_unavailable','proposal':None,'adherence_receipt':None}


def proposal_input(root,path):
    raw=project_bytes(root,path,maximum=MAX_INPUT)
    data=json.loads(raw,object_pairs_hook=pairs)
    require(isinstance(data,dict) and set(data)=={'schema_version','proposals'} and type(data['schema_version']) is int and data['schema_version']==1,'proposal_input_schema')
    require(isinstance(data['proposals'],list) and len(data['proposals'])<=MAX_PROPOSALS,'proposal_input_size_invalid')
    values={}
    for item in data['proposals']:
        require(isinstance(item,dict) and isinstance(item.get('class_id'),str),'proposal_input_identity_invalid')
        require(item['class_id'] not in values,'proposal_duplicate_class')
        values[item['class_id']]=item
    return values


@contextmanager
def output_directory(path):
    """Only the final explicit output directory can be created; no symlink walk."""
    path=Path(path).absolute();flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    fd=os.open('/',flags)
    try:
        for number,name in enumerate(path.parts[1:]):
            if number==len(path.parts)-2:
                try:os.mkdir(name,0o700,dir_fd=fd)
                except FileExistsError:pass
            child=os.open(name,flags,dir_fd=fd);os.close(fd);fd=child
        yield fd
    finally:os.close(fd)


def publish(directory,name,value):
    raw=json.dumps(value,sort_keys=True,indent=2,allow_nan=False).encode()+b'\n'
    require(len(raw)<=MAX_INPUT,'proposal_output_size_invalid')
    require(re.fullmatch(r'(?:class-[0-9a-f]{64}|inventory)\.json',name),'output_name_invalid')
    try:
        fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=directory)
    except FileExistsError:
        fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        with os.fdopen(fd,'rb') as handle:
            require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode) and handle.read(MAX_INPUT+1)==raw,'output_conflict_use_fresh_directory')
    else:
        with os.fdopen(fd,'wb') as handle:handle.write(raw);handle.flush();os.fsync(handle.fileno())
        os.fsync(directory)


def detect(root,ledger_path,output,*,threshold=3,proposals=None,profile_reference=None):
    root=Path(root).resolve();output=Path(output).absolute()
    snapshot=ledger_snapshot(ledger_path);candidates=recurrence(snapshot['rows'],threshold=threshold)
    require(len(candidates)<=MAX_PROPOSALS,'candidate_output_bound')
    inputs={} if proposals is None else proposal_input(root,proposals)
    require(set(inputs)<={row['class_id'] for row in candidates},'proposal_class_not_recurring_here')
    # Output cannot contain a source or the detector/ledger itself; do not write
    # even a harmless-looking artifact into a protected input namespace.
    sources=[Path(ledger_path).resolve(),Path(__file__).resolve()]
    if proposals is not None:sources.append(root/relative(proposals))
    for proposal in inputs.values():
        for source in [proposal.get('rule_source'),*((proposal.get('adherence') or {}).values() if isinstance(proposal.get('adherence'),dict) else [])]:
            if isinstance(source,dict) and isinstance(source.get('path'),str):
                try:sources.append(root/relative(source['path']))
                except SourceFixError:pass
    if profile_reference is not None and isinstance(profile_reference,dict) and isinstance(profile_reference.get('path'),str):
        try:sources.append(root/relative(profile_reference['path']))
        except SourceFixError:pass
    require(not any(path.is_relative_to(output) for path in sources),'output_overlaps_source')
    records=[]
    for candidate in candidates:
        raw=inputs.get(candidate['class_id'])
        result={'eligible':False,'reason':'explicit_proposal_input_required','proposal':None,'adherence_receipt':None} if raw is None else eligibility(root,raw,profile_reference=profile_reference)
        public={'schema_version':1,'kind':'source_fix_proposal' if result['proposal'] else 'source_fix_candidate',
            **candidate,'ledger_sha256':snapshot['sha256'],'observation_scope':snapshot['observation'],
            'eligible':result['eligible'],'eligibility_reason':result['reason'],'advisory_only':True,'owner_acceptance':False}
        if result['proposal']:
            value=result['proposal'];public.update({key:value[key] for key in ('rule_id','rule_version','rule_source','proposed_rule','removes','lintable','targets','adherence')})
            public['adherence_receipt']=result['adherence_receipt']
        records.append(public)
    inventory={'schema_version':1,'observation':'candidates' if records else 'observed_none','ledger_sha256':snapshot['sha256'],
        'threshold':threshold,'candidate_count':len(records),'candidates':[x['class_id'] for x in records],
        'advisory_only':True,'owner_acceptance':False}
    # Re-observe before publication so successful eligibility never silently uses
    # an old ledger while claiming a new same-board candidate set.
    require(ledger_snapshot(ledger_path)['sha256']==snapshot['sha256'],'ledger_changed')
    with output_directory(output) as directory:
        for row in records:publish(directory,row['class_id']+'.json',row)
        publish(directory,'inventory.json',inventory)
    return {'inventory':inventory,'proposals':records}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__,epilog='guide: .nightshift/guides/source-fix-proposals.md')
    parser.add_argument('--root',default='.')
    parser.add_argument('--ledger',required=True)
    parser.add_argument('--output',required=True)
    parser.add_argument('--threshold',type=int,default=3)
    parser.add_argument('--proposals')
    parser.add_argument('--parent-profile-reference',help='original indexed parent context JSON; no command or observation data')
    args=parser.parse_args(argv)
    try:
        reference=json.loads(args.parent_profile_reference,object_pairs_hook=pairs) if args.parent_profile_reference else None
        result=detect(args.root,args.ledger,args.output,threshold=args.threshold,proposals=args.proposals,profile_reference=reference)
        print(json.dumps(result['inventory'],sort_keys=True));return 0
    except SourceFixError as error:
        print(json.dumps({'observation':'unavailable','reason':str(error),'advisory_only':True}),file=sys.stderr);return 2
    except (ValueError,OSError,UnicodeError,TypeError,KeyError):
        print(json.dumps({'observation':'unavailable','reason':'source_input_unavailable','advisory_only':True}),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
