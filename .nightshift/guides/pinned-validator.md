Load when: validate a verdict (Step 5c d) or `assemble-verdict`.
Covers: runtime validator and `GATE: reject`, byte-for-byte.
Not here: briefs/template (`pinned-briefs.md`), brief/scope checks (`pinned-checks.md`), caller (`run-6.md`).
Requires: none. `verification_report.py` and tests find the block by marker: never move/retype it; checks change only through a spec.

# Pinned verifier block: verdict validator

**Verdict validator (Step 5c d).**

Explanatory notes: [validator rationale](run-3.md#validator-rationale).

```python
# NIGHTSHIFT-VERDICT-VALIDATOR-BEGIN
# usage: python3 validate_verdict.py <verdict.json> [spec-file] [surface-repo] [main-root [main-branch]]
#   -> prints report, exit 0 = auditable
import json,re,subprocess,sys
from pathlib import Path
def die(msg):print("SCHEMA:     reject: "+msg);print("GATE:       reject");sys.exit(1)
v=json.load(open(sys.argv[1]))
for k in("spec_id","branch","baseline_commit","head_commit","identity_schema_version","implementation_head_digest","verdict","acs","suites","git_footprint","scope","contamination"):
 if k not in v:die("missing top-level key '%s'"%k)
if v["identity_schema_version"]!="1.0.0":die("unsupported verifier identity schema")
if not re.fullmatch(r"[0-9a-f]{64}",v["implementation_head_digest"]):die("invalid implementation_head_digest")
if v["verdict"]not in("pass","fail","disputes_premise"):die("verdict not in enum: %r"%v["verdict"])
_cx=v["contamination"]# SPEC-NS-KIT-002-005 R2: null, or closed {class, timing} exposure object(s)
for _c in(_cx if isinstance(_cx,list)else[]if _cx is None else[_cx]):
 if not(isinstance(_c,dict)and _c.get("class")in("spec_bookkeeping","author_artifact_name","required_deliverable","author_conclusion")and _c.get("timing")in("before_derivation","after_derivation")):die("contamination must be null or {class, timing} exposure objects")
 if set(_c)-{"class","timing","detail","kit_mandated_command"}or not isinstance(_c.get("detail",""),str):die("contamination keys/detail")
 if "kit_mandated_command" in _c and type(_c["kit_mandated_command"])is not bool:die("contamination kit-command provenance must be bool")
 _substantive=_c["class"]=="author_conclusion" or(_c["class"]=="required_deliverable" and _c["timing"]=="before_derivation")
 if _substantive and v["verdict"]!="fail" and(_c["timing"]=="before_derivation" or v["verdict"]!="pass"):die("contaminated verdict: substantive exposure")
# R5/R2 (SPEC-ARGO-049): disputes_premise needs evidence + bool spec_defect; 5c(e) routes on it.
if v["verdict"]=="disputes_premise":
 d=v.get("premise_dispute")or{}
 if not d.get("claim")or not d.get("evidence"):die("disputes_premise without premise_dispute.claim + .evidence")
 if not isinstance(d.get("spec_defect"),bool):die("disputes_premise without premise_dispute.spec_defect (bool)")
# R4/R6 (SPEC-282/284): BOTH arms read-only by hash, neither masks the other; added or
# removed dirt fails, prior dirt cancels, missing sets fail.
gf=v["git_footprint"]
if not isinstance(gf,dict)or not{"baseline","head"}.issubset(gf):die("git_footprint must report both baseline and head arms")
for arm_label in("baseline","head"):
 g=gf.get(arm_label)or{}
 if g.get("tree_before")!=g.get("tree_after"):die("%s: verifier mutated the repo (tree %s -> %s)"%(arm_label,g.get("tree_before"),g.get("tree_after")))
 if "porcelain_before" not in g or "porcelain_after" not in g:die("%s: footprint must record porcelain_before and porcelain_after"%arm_label)
 _before={l for l in(g.get("porcelain_before")or "").splitlines()if l.strip()}
 _after={l for l in(g.get("porcelain_after")or "").splitlines()if l.strip()}
 _added,_removed=sorted(_after-_before),sorted(_before-_after)
 if _added:die("%s: verifier added to the working tree: %s"%(arm_label,"; ".join(_added)))
 if _removed:die("%s: verifier removed pre-existing working-tree state: %s"%(arm_label,"; ".join(_removed)))
# SPEC-300-002 R6: scope schema always required; argv[3]+argv[2] recompute the full
# verifier-baseline..verifier-head diff.
sc=v["scope"]
if not isinstance(sc,dict)or not{"checked","out_of_scope","amended"}.issubset(sc):
 die("scope must be a dict with checked/out_of_scope/amended")
for _sk in("checked","out_of_scope","amended"):
 if not isinstance(sc.get(_sk),list)or not all(isinstance(p,str)for p in sc[_sk]):
  die("scope.%s must be a list of path strings"%_sk)
if len(sys.argv)>3:
 if len(sys.argv)<=2:die("scope recomputation requires the spec-file argument (argv[2])")
 surface_repo,spec_file_for_scope=sys.argv[3],sys.argv[2]
 kit_dir=Path(spec_file_for_scope).resolve().parent.parent
 # Only the trusted parent bootstrap supplies it; never worker JSON/env.
 scope_guard=globals().get("_nightshift_trusted_scope_guard")
 if scope_guard is not None:
  import types
  if not isinstance(scope_guard,types.ModuleType):
   die("invalid trusted scope resolver")
 else:
  resolver_path=kit_dir/"scope_guard.py"
  if not resolver_path.is_file():
   die("scope recomputation requires scope_guard.py in the intended kit")
  sys.path.insert(0,str(kit_dir))
  try:
   import scope_guard# noqa: E402
   if Path(getattr(scope_guard,"__file__","")or "").resolve()!=resolver_path.resolve():
    raise ImportError("scope resolver imported outside the intended kit")
  except Exception as exc:
   die("scope recomputation resolver unavailable: "+str(exc))
 spec_text=open(spec_file_for_scope).read()
 scope=scope_guard.resolve_scope(spec_text)
 main_root=Path(sys.argv[4]).resolve()if len(sys.argv)>4 else None
 main_branch=sys.argv[5]if len(sys.argv)>5 else "main"
 diff=subprocess.run(
 ["git","diff","--no-ext-diff","--no-textconv","-z","--name-only","--diff-filter=ACDMR","verifier-baseline","verifier-head","--"],
 cwd=surface_repo,capture_output=True,
 )
 diff_paths=sorted(p for p in diff.stdout.decode("utf-8","surrogateescape").split("\0")if p)
 diff_paths=scope_guard.merge_source_intake_inventory(Path(surface_repo),diff_paths)
 project_root=Path(surface_repo)
 # BUG-336 R2: spec_relpath is project-relative like diff paths.
 try:
  spec_relpath=str(Path(spec_file_for_scope).resolve().relative_to(project_root.resolve()))
 except ValueError:
  spec_relpath=spec_file_for_scope
 if main_root is not None:
 # SPEC-413 R2: main's committed spec, not the working copy.
  main_relpath=None
  for base in(main_root,project_root.resolve()):
   try:
    rel=Path(spec_file_for_scope).resolve().relative_to(base)
   except ValueError:
    continue
   if rel.parts and rel.parts[0]in("verifier-baseline","verifier-head"):
    rel=Path(*rel.parts[1:])
   main_relpath=str(rel)
   break
  if main_relpath is None:
   main_relpath=spec_relpath
  shown=subprocess.run(
  ["git","show",main_branch+":"+main_relpath],
  cwd=main_root,capture_output=True,text=True,
  )
  if shown.returncode!=0:
   die("cannot read %s:%s from %s for scope recomputation"%(main_branch,main_relpath,main_root))
  spec_text=shown.stdout
  scope=scope_guard.scope_from_main(main_root,main_relpath,main_branch)
 amend_globs=[]
 heading=re.search(r"^## Scope Amendments\s*$([\s\S]*?)(?=^## |\Z)",spec_text,re.M)
 if heading:
  for line in heading.group(1).split("\n"):
   s=line.strip()
   if not s.startswith("|")or re.match(r"^\|[\s:|-]*\|?$",s):
    continue
   cells=[c.strip()for c in s.strip("|").split("|")]
   if not any(cells)or cells[0]=="Date" or len(cells)<5 or not cells[1]:
    continue
   amend_globs.append(cells[1])
 computed_out,computed_amended=[],[]
 for p in diff_paths:
  d=scope_guard.classify_write(p,scope,project_root,kit_dir,spec_relpath)
  if d.allowed:
   continue
  if any(scope_guard._glob_match(g,p)for g in amend_globs):
   computed_amended.append(p)
  else:
   computed_out.append(p)
 if sorted(sc["checked"])!=diff_paths:
  die("scope.checked disagrees with the verifier-baseline..verifier-head diff")
 if sorted(sc["out_of_scope"])!=sorted(computed_out):
  die("scope.out_of_scope disagrees with recomputed classification")
 if sorted(sc["amended"])!=sorted(computed_amended):
  die("scope.amended disagrees with recomputed classification")
# R3 — per-AC status, and every AC in the spec covered.
if not v["acs"]:die("no per-AC statuses")
for a in v["acs"]:
 if a.get("status")not in("pass","fail","unverifiable"):die("%s: bad status %r"%(a.get("id"),a.get("status")))
 if not isinstance(a.get("evidence"),str)or not a["evidence"].strip():die("%s: evidence must be a non-empty string"%a.get("id"))
if len(sys.argv)>2:
 spec_text=open(sys.argv[2]).read()
 ac_section=re.search(r"^##\s+Acceptance Criteria\s*$(.*?)(?=^##\s|\Z)",spec_text,re.M|re.S)
 want=set(re.findall(r"\bAC\d+\b",ac_section.group(1)if ac_section else spec_text))
 missing=sorted(want-{a.get("id")for a in v["acs"]})
 if missing:die("ACs not covered: %s"%",".join(missing))
# SPEC-NS-KIT-319: observation IDs never replace native completeness.
_source_plan=globals().get('_nightshift_dispatch_plan')or{}
if 'source_review_contract' in _source_plan:
 _source_checker=globals().get('_nightshift_source_review_checker')
 if _source_checker is None:die('source_review_parent_validator_required')
 try:_source_checker(_source_plan,v)
 except(ValueError,KeyError,TypeError,OSError)as e:die(str(e))
# SPEC-NS-KIT-281: public clause text is no parent capture authority.
_ap=globals().get('_nightshift_dispatch_plan')or{}
if not isinstance(_ap,dict):die('attestation_approval_mismatch: invalid dispatch plan')
_attested=_ap.get('attested_clauses')
if _attested or any(a.get('attested_clauses')not in(None,[])for a in v['acs']):
 _checker=globals().get('_nightshift_attestation_checker')
 if _checker is None or len(sys.argv)<=2:die('attestation_approval_mismatch: trusted parent validator required')
 try:_checker(open(sys.argv[2]).read(),v,_attested)
 except ValueError as e:die(str(e))
# SPEC-392: first-scaffold unavailability is no pass; only exact-ref arms (BUG-NS-KIT-349:
# plan, else argv[3]/verifier-<arm>) prove it; others stay strict.
_P=globals().get("_nightshift_dispatch_plan")or{}
def arm_dir(a):
 w=_P.get("arm_working_directories")or{}
 return Path(w.get(a)or Path(sys.argv[3])/("verifier-"+a)).resolve()
def first_scaffold_unavailable(s):
 import hashlib,shlex
 from pathlib import PurePosixPath
 proof=s.get("baseline_unavailable")
 if not isinstance(proof,dict)or proof.get("schema_version")!="1.0.0" or proof.get("reason")!="first_scaffold_absent":
  die("baseline_unavailable: unsupported or missing first-scaffold proof")
 if len(sys.argv)<=3:
  die("baseline_unavailable requires the assigned standalone surface")
 root=Path(sys.argv[3]).resolve()
 def git(*args,cwd=root):
  result=subprocess.run(["git",*args],cwd=cwd,capture_output=True,timeout=30)
  if result.returncode:die("baseline_unavailable: Git proof unavailable")
  return result.stdout
 def safe_path(value):
  if not isinstance(value,str)or not value or "\\" in value:
   die("baseline_unavailable: unsafe relative path")
  path=PurePosixPath(value)
  if path.is_absolute()or ".." in path.parts or str(path)!=value or value==".":
   die("baseline_unavailable: unsafe relative path")
  return value
 for arm in("baseline","head"):
  revision=git("rev-parse","verifier-"+arm).decode().strip()
  if proof.get(arm+"_commit")!=revision or v[arm+"_commit"]!=revision:
   die("baseline_unavailable: assigned revision mismatch")
  directory=arm_dir(arm)
  if not directory.is_dir()or git("rev-parse","HEAD",cwd=directory).decode().strip()!=revision:
   die("baseline_unavailable: assigned arm mismatch")
 paths=proof.get("scaffold_paths")
 if not isinstance(paths,list)or not paths or len(set(paths))!=len(paths):
  die("baseline_unavailable: missing or duplicate scaffold paths")
 for path in paths:
  path=safe_path(path)
  for arm,expected in(("baseline",False),("head",True)):
   result=subprocess.run(["git","cat-file","-e","verifier-"+arm+":"+path],cwd=root,capture_output=True,timeout=30)
   if(result.returncode==0)!=expected:
    die("baseline_unavailable: scaffold must be absent at baseline and present at head")
 guard=proof.get("guard")or{}
 guard_path=safe_path(guard.get("path"))
 blob=git("show","verifier-baseline:"+guard_path)
 if guard.get("sha256")!=hashlib.sha256(blob).hexdigest():
  die("baseline_unavailable: tracked guard hash mismatch")
 try:
  argv=shlex.split(s.get("command",""))
 except ValueError:
  die("baseline_unavailable: invalid command")
 if len(argv)<2 or argv[0]not in("bash","sh","python3")or argv[1]!=guard_path or proof.get("command")!=s.get("command"):
  die("baseline_unavailable: command must directly invoke the tracked guard")
 guard_file=arm_dir("baseline")/guard_path
 if not guard_file.is_file()or guard_file.is_symlink()or not guard_file.resolve().is_relative_to(arm_dir("baseline"))or guard_file.read_bytes()!=blob:
  die("baseline_unavailable: assigned guard differs from tracked baseline")
 config_path=safe_path(proof.get("config_path"))
 import yaml
 for arm in("baseline","head"):
  try:
   config={}
   for doc in yaml.safe_load_all(git("show","verifier-"+arm+":"+config_path).decode()):
    if isinstance(doc,dict):config.update(doc)
  except(yaml.YAMLError,UnicodeError):
   die("baseline_unavailable: invalid tracked configuration")
  if(config.get("commands")or{}).get("test")!=s.get("command"):
   die("baseline_unavailable: command disagrees with configured test command")
 samples=s.get("samples")or{}
 if not all(isinstance(samples.get(a),list)and len(samples[a])==3 for a in("baseline","head")):
  die("baseline_unavailable requires three actual attempts per arm")
 for sample in samples["baseline"]:
  if sample.get("executed")is not True or any(type(sample.get(k))is not int or sample[k]!=value for k,value in(("exit_code",78),("discovered",0),("passed",0),("failed",0),("skipped",0)))or sample.get("failing")!=[]:
   die("baseline_unavailable: baseline must report executed exit78 with zero discovery")
  if not re.fullmatch(r"[0-9a-f]{64}",str(sample.get("output_sha256",""))):
   die("baseline_unavailable: missing attempt output digest")
 for sample in samples["head"]:
  if sample.get("executed")is not True or any(type(sample.get(k))is not int or sample[k]!=value for k,value in(("exit_code",0),("failed",0),("skipped",0)))or sample.get("failing")!=[]or type(sample.get("passed"))is not int or sample["passed"]<=0 or type(sample.get("discovered"))is not int or sample["discovered"]!=sample["passed"]:
   die("baseline_unavailable: head requires actual nonzero discovery, no failure or skip")
 classification=s.get("classification")or{}
 if set(classification)!=({"regressed","newly_flaky","flaky_observed","fixed","flake_resolved"}|({"known_flaky_waived"}if "known_flaky_waived" in classification else set()))or any(value!=[]for value in classification.values()):
  die("baseline_unavailable cannot claim regression or fix comparison")
 baseline=arm_dir("baseline")
 def footprint():
  return(git("rev-parse","HEAD^{tree}",cwd=baseline),git("status","--porcelain=v1","--untracked-files=all",cwd=baseline))
 before=footprint()
 for sample in samples["baseline"]:
  try:
   if 'source_review_contract' in _source_plan:
    _source_checker(_source_plan,v)# Fresh again before original bounded guard reproduction.
   observed=subprocess.run(argv,cwd=baseline,capture_output=True,timeout=30)
  except(OSError,subprocess.TimeoutExpired):
   die("baseline_unavailable: bounded guard reproduction unavailable")
  if footprint()!=before:
   die("baseline_unavailable: guard reproduction mutated its assigned arm")
  if observed.returncode!=78 or hashlib.sha256(observed.stdout+observed.stderr).hexdigest()!=sample["output_sha256"]:
   die("baseline_unavailable: actual guard result disagrees with attempt")
lines,match=[],True
_kf_any='known_flaky' in v or any('known_flaky' in row or 'known_flaky_waived' in(row.get('classification')or{})for row in v['suites'])
if _kf_any:
 _summary_checker=globals().get('_nightshift_known_flaky_summary_checker')
 if not callable(_summary_checker):die('known_flaky_trusted_dispatch_context_required')
 try:_summary_checker(v)
 except(ValueError,TypeError,KeyError,OSError)as error:die(str(error))
for s in v["suites"]:
 _waived,_known=set(),None
 if 'known_flaky' in s or 'known_flaky_waived' in(s.get('classification')or{}):
  _checker=globals().get('_nightshift_known_flaky_checker')
  if not callable(_checker):die('known_flaky_trusted_dispatch_context_required')
  try:_known=_checker(s)
  except(ValueError,TypeError,KeyError,OSError)as error:die(str(error))
  if _known is not None:
   _waived=set(_known['known_flaky_waived'])
   _remaining={name for sample in(s.get('samples')or{}).get('head',[])for name in sample.get('failing',[])}-_waived
   if _remaining and not _known['register_findings']and v['verdict']=='pass':die('unregistered_failure_blocks')
   lines.append('  KNOWN_FLAKY: ids=%s count=%d references=%s findings=%s'%(sorted(_waived),_known['waived_count'],_known['entry_references'],_known['register_findings']))
 if "baseline_unavailable" in s:
  first_scaffold_unavailable(s)
  lines.append("  %-24s baseline=unavailable (first_scaffold_absent; comparison unavailable); head=executed"%s.get("name"))
  continue
 candidate_only=s.get('baseline_not_required')
 if candidate_only:
  _p=globals().get('_nightshift_dispatch_plan')
  if not isinstance(_p,dict)or(_p.get('sampling')or{}).get('policy')!='candidate_first_conditional_baseline':
   die('candidate-only evidence requires parent dispatch policy')
  if candidate_only!={'policy':'candidate_first_conditional_baseline','reason':'no_unresolved_comparison'}:
   die('invalid conditional baseline decision')
  if(s.get('samples')or{}).get('baseline')not in(None,[]):
   die('candidate-only decision conflicts with baseline samples')
  head=(s.get('samples')or{}).get('head')
  if not isinstance(head,list)or not head:
   die('candidate-only decision still requires real head samples')
  for one in head:
   if _waived:
    if set(one.get("failing")or[])-_waived:die("candidate-only known-flaky decision retains unregistered failures")
    continue# trusted guard recomputation already checked normal nonzero execution
   if one.get('executed')is False or one.get('reused')or one.get('exit_code',0)!=0 or one.get('failed',0)!=0 or one.get('failing')!=[]or type(one.get('passed'))is not int or one['passed']<=0:
    die('candidate-only decision requires passing independently executed head suite')
  need=3 if s.get('flaky_suspected')or s.get('launch_failures')else 1
  if len(head)<need:
   die('candidate-only decision lacks required head samples')
  if any((s.get('classification')or{}).get(key)!=[]for key in('regressed','newly_flaky','flaky_observed','fixed','flake_resolved')):
   die('candidate-only evidence cannot claim comparative findings')
  lines.append('  %s candidate=executed; baseline=not required (no unresolved comparison)'%s.get('name'))
  continue
 arms={}
 for arm in("baseline","head"):
  smp=(s.get("samples")or{}).get(arm)
  if not smp:die("%s: no %s samples"%(s.get("name"),arm))
  for i,one in enumerate(smp):
  # R3 (SPEC-282): a sample is an actual run; explicit non-execution is rejected.
   if one.get("executed")is False:die("%s/%s[%d]: declared executed:false — controlled evidence gap, not a passing sample"%(s.get("name"),arm,i))
   # R3: names, not totals.
   if not isinstance(one.get("failing"),list):die("%s/%s[%d]: totals-only verdict, no failing-name list"%(s.get("name"),arm,i))
   # SPEC-NS-KIT-002-002 R7: baseline-only reuse; digest/failing names match the arm's
   # projected ledger and the plan's record (BUG-NS-KIT-349); never an independent run.
   if "reused" in one or "ledger_digest" in one:
    if arm!="baseline":die("%s/%s[%d]: reused sample on the head arm is not allowed; head needs an independent run"%(s.get("name"),arm,i))
    if one.get("reused")is not True or not re.fullmatch(r"[0-9a-f]{64}",str(one.get("ledger_digest",""))):die("%s/%s[%d]: reused sample needs reused: true and a lowercase 64-hex ledger_digest"%(s.get("name"),arm,i))
    if len(sys.argv)>3:
     import hashlib
     try:_led=json.load(open(arm_dir("baseline")/".nightshift-ledger"/"baseline.json"))
     except(OSError,ValueError):die("%s/%s[%d]: reused sample ledger_digest unverifiable: no readable baseline ledger"%(s.get("name"),arm,i))
     try:
      _body=json.dumps({k:x for k,x in _led.items()if k!="receipt_digest"},sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()
      _ok=_led.get("receipt_digest")==one["ledger_digest"]==hashlib.sha256(_body).hexdigest()
      _names=sorted(t for t,e in(_led.get("tests")or{}).items()if isinstance(e,dict)and e.get("status")=="fail")
     except(OSError,ValueError,AttributeError):
      _ok,_names=False,None
     if not _ok:die("%s/%s[%d]: reused sample ledger_digest does not match the projected ledger"%(s.get("name"),arm,i))
     _lb=_P.get("ledger_baseline")or{}
     if _P and(_lb.get("status"),_lb.get("record_digest"))!=("matched",one["ledger_digest"]):die("%s/%s[%d]: reused sample is not the dispatch's matched ledger"%(s.get("name"),arm,i))
     if sorted(one["failing"])!=_names:die("%s/%s[%d]: reused sample failing names disagree with the projected ledger"%(s.get("name"),arm,i))
   if "failed" in one and one["failed"]!=len(one["failing"]):die("%s/%s[%d]: failed=%s but %d names"%(s.get("name"),arm,i,one["failed"],len(one["failing"])))
   # Zero counts and no failing names cannot prove a suite ran.
   if one.get("passed",0)==0 and one.get("failed",0)==0 and not one["failing"]:
    die("%s/%s[%d]: zero-count placeholder — no evidence the suite actually ran"%(s.get("name"),arm,i))
  sets=[set(o["failing"])-_waived for o in smp]
  arms[arm]=(set().union(*sets)if sets else set(),set.intersection(*sets)if sets else set(),len(sets),sum(1 for o in smp if not o.get("reused")))
 (b_any,b_all,b_n,b_real),(h_any,h_all,h_n,h_real)=arms["baseline"],arms["head"]
 # R4: one draw per arm is never a difference. SPEC-NS-KIT-002-003: unsupported launch failure = disagreement.
 for lf in s.get("launch_failures")or[]:
  if not isinstance(lf,dict)or not str(lf.get("failed_run","")).strip():die("%s: launch failure: failed run dropped"%s.get("name"))
  if lf.get("counts_as_pass")is not False:die("%s: launch failure: counted as a pass"%s.get("name"))
 launch_unsupported=any(lf.get("classification")!="launch_infrastructure_supported" or not isinstance(lf.get("control_probe"),dict)or not str(lf["control_probe"].get("run","")).strip()for lf in(s.get("launch_failures")or[]))
 need=3 if(s.get("flaky_suspected")or launch_unsupported or b_any!=h_any or b_any!=b_all or h_any!=h_all)else 1
 _p=globals().get("_nightshift_dispatch_plan")
 _c=globals().get("_nightshift_sampling_checker")
 if _c is not None and isinstance(_p,dict)and(_p.get("sampling")or{}).get("expected_baseline_fix")is not None:
  try:_f=_c(s,plan=_p,footprint=gf,verdict=v)
  except ValueError as e:die(str(e))
  lines.append("  SAMPLING: eligible=%s reason=%s; observed correction only, determinism and future flakes unestablished"%(_f["eligible"],_f["reason"]))
  if _f["eligible"]:need=1# trusted operational eligibility proves every ordered suite
  # SPEC-NS-KIT-002-002 R7: a reused draw never counts toward 3; head needs a real run.
 b_have=b_n if need==1 else b_real
 if min(b_have,h_real)<need:die("%s: %d/%d samples but %d per arm required (single-draw comparison is not a valid verdict)"%(s.get("name"),b_have,h_real,need))
 rec={"regressed":sorted(h_all-b_any),"newly_flaky":sorted((h_any-h_all)-b_any),
 "flaky_observed":sorted((h_any-h_all)|((b_any-b_all)&h_any)),
 "fixed":sorted(b_all-h_any),"flake_resolved":sorted((b_any-b_all)-h_any)}
 if _known is not None or "known_flaky_waived" in(s.get("classification")or{}):rec["known_flaky_waived"]=sorted(_waived)
 dec={k:sorted(s.get("classification",{}).get(k,[]))for k in rec}
 if dec!=rec:match=False
 lines.append("  %-24s regressed=%s newly_flaky=%s flaky_observed=%s fixed=%s flake_resolved=%s"%(s.get("name"),rec["regressed"],rec["newly_flaky"],rec["flaky_observed"],rec["fixed"],rec["flake_resolved"]))
print("SCHEMA:     ok")
print("RECOMPUTED:")
for l in lines:print(l)
print("DECLARED_MATCH: "+("yes" if match else "no"))
print("VERDICT:    "+v["verdict"])
print("GATE:       "+("accept" if match else "reject"))
sys.exit(0 if match else 1)
# NIGHTSHIFT-VERDICT-VALIDATOR-END
```

`GATE: reject`: **not auditable** (declared numbers contradict samples).
Treat as missing verdict: no merge; controller-backed unblock with
`Nightshift-Blocker-Class: evidence_gap`.

`runtime-captured` AC rewording cannot supply out-of-surface evidence. Preserve
original AC text, approved clause partition and each AC's passing independent remainder.