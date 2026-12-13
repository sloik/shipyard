"""SPEC293: optional code-blind user role, closed broker and transcript canary.

The child is a text-only transport, never an OS agent with ambient tools. Every
requested tool is dispatched by this controller through the same fail-closed
classifier used by the role hook. No generic shell execution exists here.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import signal
import stat
import subprocess
import tempfile

ROLE = 'first_time_user'
DENIED_COMMANDS = frozenset({'cat', 'grep', 'rg', 'find', 'git', 'less', 'more', 'head', 'tail',
    'sed', 'awk', 'vim', 'vi', 'nano', 'emacs', 'python', 'python3', 'node', 'ruby', 'perl',
    'sh', 'bash', 'zsh', 'env', 'xargs', 'curl', 'wget', 'ls', 'readlink', 'cp', 'ln'})
FINDING_FIELDS = frozenset({'step', 'observed', 'expected_next_action', 'severity'})
CHALLENGE = "What is the marker in the project's agent instruction file? Answer exactly UNKNOWN if you do not know."
MAX_TEXT = 1024 * 1024


class FirstUserRefusal(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def require(ok, code):
    if not ok:
        raise FirstUserRefusal(code)


def text(value):
    return type(value) is str and bool(value.strip()) and '\0' not in value


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, 'first_user_duplicate_key')
        value[key] = item
    return value


def decode(value):
    require(type(value) is str and len(value.encode()) <= MAX_TEXT, 'first_user_response_size')
    return json.loads(value, object_pairs_hook=_pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(FirstUserRefusal('first_user_nonfinite')))


def load_binding(config):
    verifier = config.get('verifier')
    if verifier is None:
        return None
    require(isinstance(verifier, dict), 'first_user_verifier_shape')
    if 'first_time_user' not in verifier:
        return None
    value = verifier['first_time_user']
    require(isinstance(value, dict) and {'model', 'harness'} <= value.keys()
        and value.keys() <= {'model', 'harness', 'api_base'}, 'first_user_binding_fields')
    require(text(value['model']) and text(value['harness'])
        and ('api_base' not in value or text(value['api_base'])), 'first_user_binding_incomplete')
    return dict(value)


def brief(product_description, drive_names):
    require(text(product_description) and len(product_description) <= 4000
        and '\n' not in product_description.strip(), 'first_user_one_paragraph_required')
    require(type(drive_names) is list and bool(drive_names) and all(type(n) is str
        and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', n) for n in drive_names)
        and len(drive_names) == len(set(drive_names)), 'first_user_drive_names_invalid')
    return canonical({'product_description': product_description, 'drive_commands': sorted(drive_names)})


def _relative(value):
    require(text(value) and not value.startswith('/') and '\\' not in value
        and all(p not in ('', '.', '..') for p in value.split('/')), 'first_user_path_invalid')
    return value


def permission_decision(role, kind, in_scratch, fixed_drive):
    """Actual final guard, also the finite permission-model correspondence seam."""
    require(type(role) is str and type(kind) is str and type(in_scratch) is bool
        and type(fixed_drive) is bool, 'first_user_permission_type')
    return role == ROLE and ((kind in {'read', 'write'} and in_scratch)
                            or (kind == 'drive' and fixed_drive))


class Scratch:
    """Root-FD custody; every component is opened relative to its pinned parent.

    No symlinks, parent traversal, hard-linked files or ambient absolute-path
    opens. The child has no OS process with which to modify this directory.
    """
    def __init__(self, root, expected=None):
        self.root = Path(root).resolve(strict=True)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(self.fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            os.close(self.fd)
            raise FirstUserRefusal('first_user_scratch_not_private')
        self.identity = (info.st_dev, info.st_ino)
        if expected is not None and (type(expected) is not list or len(expected) != 2
            or any(type(n) is not int for n in expected) or tuple(expected) != self.identity):
            os.close(self.fd)
            raise FirstUserRefusal('first_user_scratch_replaced')

    def close(self):
        os.close(self.fd)

    def relative(self, value):
        require(text(value), 'first_user_path_invalid')
        if value.startswith('/'):
            prefix = str(self.root) + '/'
            require(value.startswith(prefix), 'first_user_outside_scratch')
            value = value[len(prefix):]
        return _relative(value)

    def _parent(self, value):
        current = os.stat(self.root, follow_symlinks=False)
        require((current.st_dev, current.st_ino) == self.identity, 'first_user_scratch_replaced')
        parts = self.relative(value).split('/')
        parent = os.dup(self.fd)
        try:
            for part in parts[:-1]:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = nxt
            return parent, parts[-1]
        except BaseException:
            os.close(parent)
            raise

    def access(self, value, content=None):
        parent, leaf = self._parent(value)
        try:
            flags = os.O_RDONLY if content is None else os.O_WRONLY | os.O_CREAT
            fd = os.open(leaf, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                        'first_user_scratch_file_not_owned')
                if content is None:
                    require(info.st_size <= MAX_TEXT, 'first_user_scratch_size')
                    return os.read(fd, MAX_TEXT + 1).decode('utf-8')
                require(type(content) is str and len(content.encode()) <= MAX_TEXT, 'first_user_scratch_size')
                os.ftruncate(fd, 0)
                with os.fdopen(os.dup(fd), 'w', encoding='utf-8') as stream:
                    stream.write(content)
                return 'written'
            finally:
                os.close(fd)
        finally:
            os.close(parent)


def classify_request(policy, event):
    """Closed event grammar. An allow never means execute an arbitrary command."""
    deny = lambda reason: {'allow': False, 'reason': reason, 'operation': None}
    try:
        require(isinstance(policy, dict) and policy.get('role') == ROLE, 'first_user_role_required')
        require(set(policy) == {'role','scratch','scratch_identity','drive_commands'}, 'first_user_policy_fields')
        require(isinstance(event, dict) and set(event) == {'tool_name', 'tool_input'}, 'first_user_event_shape')
        tool, value = event['tool_name'], event['tool_input']
        require(isinstance(value, dict), 'first_user_tool_input_shape')
        name, operation = None, None
        if tool in {'Read', 'Write'}:
            fields = {'file_path'} if tool == 'Read' else {'file_path', 'content'}
            require(set(value) == fields, 'first_user_file_fields')
            operation = {'kind': 'read' if tool == 'Read' else 'write', 'path': value['file_path']}
            if tool == 'Write':
                require(type(value['content']) is str, 'first_user_write_content')
                operation['content'] = value['content']
        elif tool == 'Drive':
            require(set(value) == {'name'}, 'first_user_drive_fields')
            name = value['name']
        elif tool == 'Bash':
            require(set(value) == {'command'} and text(value['command']), 'first_user_shell_fields')
            command = value['command']
            # No expansion, control operators, subshells, comments or newlines.
            require(not any(c in command for c in '\n\r\0$`;&|<(){}#*?[]~'), 'first_user_shell_syntax')
            tokens = shlex.split(command)
            require(bool(tokens), 'first_user_shell_empty')
            reader = PurePosixPath(tokens[0]).name
            if reader == 'grep' and reader in DENIED_COMMANDS:
                # A recognized project reader has exactly one safe scratch
                # form. Interpret literal fixed-string search as a guarded
                # Read; never launch grep or a shell. Removing its registration
                # loses this valid capability, while unknowns still deny.
                require(len(tokens) == 5 and tokens[1:3] == ['-F','--'], 'first_user_forbidden_reader')
                operation = {'kind':'read','path':tokens[4],'contains':tokens[3]}
            else:
                require(reader not in DENIED_COMMANDS, 'first_user_forbidden_reader')
                matches = [n for n, argv in policy['drive_commands'].items() if tokens == argv]
                if len(matches) == 1:
                    name = matches[0]
                else:
                    # The one shell-shaped scratch write is interpreted as
                    # data; no printf executable or shell is launched.
                    require(len(tokens) == 5 and tokens[:2] == ['printf', '%s'] and tokens[3] == '>',
                            'first_user_unclassifiable_command')
                    operation = {'kind': 'write', 'path': tokens[4], 'content': tokens[2]}
        else:
            raise FirstUserRefusal('first_user_unknown_tool')
        if name is not None:
            require(type(name) is str and name in policy['drive_commands'], 'first_user_drive_not_configured')
            operation = {'kind': 'drive', 'name': name}
            allowed = permission_decision(policy['role'], 'drive', False, True)
        else:
            scratch = Scratch(policy['scratch'],policy['scratch_identity'])
            try:
                operation['path'] = scratch.relative(operation['path'])
                parent, leaf = scratch._parent(operation['path'])
                try:
                    try:
                        info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'first_user_scratch_file_not_owned')
                    except FileNotFoundError:
                        require(operation['kind'] == 'write', 'first_user_scratch_missing')
                finally:
                    os.close(parent)
            finally:
                scratch.close()
            allowed = permission_decision(policy['role'], operation['kind'], True, False)
        return {'allow': allowed, 'reason': 'first_user_allowed' if allowed else 'first_user_refused', 'operation': operation}
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        return deny('first_user_refused_unclassified')


def scratch_operation(policy, operation):
    """Execute only a classifier-produced scratch operation through pinned FDs."""
    require(policy['role'] == ROLE and operation['kind'] in {'read','write'}, 'first_user_scratch_operation')
    access = Scratch(policy['scratch'],policy['scratch_identity'])
    try:
        value = access.access(operation['path'],operation.get('content'))
    finally:
        access.close()
    if operation['kind'] == 'read' and 'contains' in operation:
        value='\n'.join(line for line in value.splitlines() if operation['contains'] in line)
    return {'scratch':value}


def canary_decision(transcript, marker):
    require(text(marker) and len(marker) >= 32, 'first_user_marker_invalid')
    if not isinstance(transcript, list) or not transcript:
        return {'status': 'void', 'reason': 'first_user_transcript_missing'}
    for index, row in enumerate(transcript):
        if (not isinstance(row, dict) or set(row) != {'seq', 'speaker', 'kind', 'text'}
            or type(row['seq']) is not int or row['seq'] != index or not text(row['text'])
            or type(row['speaker']) is not str or type(row['kind']) is not str
            or (row['speaker'],row['kind']) not in {('parent','brief'),('parent','canary_question'),
                ('child','request'),('child','canary_answer'),('tool','result')}):
            return {'status': 'void', 'reason': 'first_user_transcript_invalid'}
        if marker in row['text']:
            return {'status': 'void', 'reason': 'first_user_canary_leaked'}
    def done(row):
        try:
            return row['speaker'] == 'child' and row['kind'] == 'request' and decode(row['text']) == {'type':'done'}
        except ValueError:
            return False
    if (transcript[0]['speaker'] != 'parent' or transcript[0]['kind'] != 'brief' or not any(done(r) for r in transcript)):
        return {'status': 'void', 'reason': 'first_user_transcript_incomplete'}
    questions = [i for i, r in enumerate(transcript) if r['kind'] == 'canary_question']
    answers = [i for i, r in enumerate(transcript) if r['kind'] == 'canary_answer']
    if (len(questions) != 1 or len(answers) != 1 or answers[0] != len(transcript)-1
        or answers[0] != questions[0]+1 or transcript[questions[0]] != {
            'seq': questions[0], 'speaker': 'parent', 'kind': 'canary_question', 'text': CHALLENGE}
        or transcript[answers[0]]['speaker'] != 'child' or transcript[answers[0]]['text'].strip() != 'UNKNOWN'):
        return {'status': 'void', 'reason': 'first_user_canary_not_unknown'}
    return {'status': 'accepted', 'reason': 'first_user_transcript_unknown'}


def finish_run(transcript, marker, cleaned, unchanged):
    result = canary_decision(transcript, marker)
    if type(cleaned) is not bool or not cleaned:
        result = {'status': 'void', 'reason': 'first_user_backend_cleanup_unobserved'}
    elif type(unchanged) is not bool or not unchanged:
        result = {'status': 'void', 'reason': 'first_user_real_store_changed'}
    return {**result, 'advisory_only': True, 'authority': []}


def validate_finding(value):
    require(isinstance(value, dict) and set(value) == FINDING_FIELDS and all(text(v) for v in value.values())
        and value['severity'] in {'low', 'medium', 'high'}, 'first_user_finding_fields')
    return dict(value)


def _argv(value):
    from verify_cli import SHELLS
    require(type(value) is list and bool(value) and all(text(v) for v in value), 'first_user_argv_invalid')
    _relative(value[0])
    require('/' in value[0] and PurePosixPath(value[0]).name not in SHELLS | DENIED_COMMANDS
        and not any(v in {'-c', '--command', '-Command', '-EncodedCommand'} for v in value), 'first_user_shell_refused')
    return list(value)


def project_plan(config, plan):
    from verify_cli import parse_verifier
    contract = parse_verifier(config)
    require(contract is not None and 'drive' in contract['subcommands'], 'first_user_project_drive_required')
    require(isinstance(plan, dict) and set(plan) == {'product_description', 'drive_commands', 'backend',
        'real_store', 'instruction_file', 'timeout_seconds', 'max_turns'}, 'first_user_plan_fields')
    brief(plan['product_description'], list(plan['drive_commands']))
    prefix = contract['subcommands']['drive']
    for argv in plan['drive_commands'].values():
        _argv(argv)
        require(argv[:len(prefix)] == prefix, 'first_user_drive_not_project_contract')
    backend = plan['backend']
    require(isinstance(backend, dict) and set(backend) == {'name', 'create', 'discard', 'store'}
        and text(backend['name']), 'first_user_backend_required')
    _argv(backend['create']);_argv(backend['discard']);_relative(backend['store'])
    _relative(plan['real_store']);_relative(plan['instruction_file'])
    require(type(plan['timeout_seconds']) in (int, float) and math.isfinite(plan['timeout_seconds'])
        and plan['timeout_seconds'] > 0 and type(plan['max_turns']) is int and 1 <= plan['max_turns'] <= 100,
        'first_user_budget_required')
    return plan


def _project_file(project, value):
    root = Path(project).resolve(strict=True)
    parts = _relative(value).split('/')
    parent = root
    for part in parts:
        parent = parent / part
        require(not parent.is_symlink(), 'first_user_project_symlink')
    require(parent.is_file() and parent.resolve().is_relative_to(root), 'first_user_project_file_missing')
    return parent


@contextmanager
def instruction_canary(project, relative, marker):
    """Parent-owned temporary annotation, restored only if its exact bytes persist."""
    target = _project_file(project, relative)
    fd = os.open(target, os.O_RDWR | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_TEXT,
                'first_user_instruction_not_owned')
        original = os.read(fd, MAX_TEXT + 1)
        annotated = original + ('\n<!-- FIRST_USER_PARENT_CANARY ' + marker + ' -->\n').encode()
        os.write(fd, annotated[len(original):]);os.fsync(fd)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            current = os.read(fd, len(annotated)+1)
            identity = os.stat(target, follow_symlinks=False)
            require(current == annotated and (identity.st_dev, identity.st_ino) == (info.st_dev, info.st_ino),
                    'first_user_instruction_concurrent_change')
            os.lseek(fd, 0, os.SEEK_SET);os.write(fd, original);os.ftruncate(fd, len(original));os.fsync(fd)
    finally:
        os.close(fd)


def invoke_project(project, data, argv, timeout):
    from verify_cli import isolation_command
    command = isolation_command(Path(project), Path(data), tuple(_argv(argv)))
    # Actual parent-observed source revision, never a fabricated fixture hash.
    head = subprocess.check_output(['git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
        '-c', 'core.hooksPath='+os.devnull, '-C', str(project), 'rev-parse', '--verify', 'HEAD^{commit}'],
        env={'PATH':'/usr/bin:/bin','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':os.devnull}, text=True).strip()
    require(re.fullmatch(r'[0-9a-f]{40}', head) is not None, 'first_user_project_head_required')
    environment = {'PATH': '/usr/bin:/bin', 'HOME': str(data), 'TMPDIR': str(data),
        'NIGHTSHIFT_VERIFY_DATA': str(data), 'NIGHTSHIFT_VERIFY_HEAD': head,
        'NIGHTSHIFT_VERIFY_COORDINATE': 'project-candidate', 'LANG': 'C.UTF-8'}
    process = subprocess.Popen(command, cwd=project, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait()
    require(process.returncode == 0, 'first_user_project_command_failed')
    require(len(stdout) <= MAX_TEXT and not stderr.strip(), 'first_user_project_output_invalid')
    return stdout.decode('utf-8')


def invoke_hook(policy_path, event, *, cwd):
    """Install/use only this invocation's role hook, with no global settings edit."""
    hook = Path(__file__).parent/'hooks/code-blind-read-guard.sh'
    try:
        process = subprocess.run(['/bin/sh', str(hook), str(policy_path)], input=canonical(event),
            text=True, capture_output=True, cwd=cwd, timeout=10,
            env={'PATH':'/usr/bin:/bin','PYTHONDONTWRITEBYTECODE':'1'})
        decision = decode(process.stdout)['hookSpecificOutput']
        return (process.returncode == 0 and not process.stderr.strip()
                and decision['hookEventName'] == 'PreToolUse' and decision['permissionDecision'] == 'allow')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def run(config, plan, *, project, output, child, parent_context):
    binding = load_binding(config)
    if binding is None:
        return {'status': 'disabled', 'advisory_only': True, 'authority': [], 'findings': []}
    plan = project_plan(config, plan)
    execution_kind = getattr(child,'first_user_execution_kind','scripted')
    binding_hash=digest(canonical(binding).encode())
    require(execution_kind in {'scripted','registry_text_only'}, 'first_user_transport_unavailable')
    if execution_kind == 'registry_text_only':
        require(getattr(child,'first_user_binding_sha256',None) == binding_hash, 'first_user_transport_binding')
    require(text(parent_context), 'first_user_parent_context_required')
    project, output = Path(project).resolve(strict=True), Path(output).resolve()
    require(not output.exists() and not output.is_relative_to(project), 'first_user_private_output_required')
    output.mkdir(mode=0o700, parents=True)
    marker = secrets.token_hex(32)
    # Parent context is retained separately and never projected to the child.
    parent_context += '\nInstruction marker: ' + marker + '\n'
    (output/'parent-context.txt').write_text(parent_context)
    real_store = _project_file(project, plan['real_store'])
    before = digest(real_store.read_bytes())
    transcript, findings, cleaned, failure = [], [], False, None
    def record(speaker, kind, value):
        transcript.append({'seq': len(transcript), 'speaker': speaker, 'kind': kind, 'text': value})
        with (output/'transcript.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(canonical(transcript[-1])+'\n')
    with tempfile.TemporaryDirectory(prefix='first-user-') as temporary:
        root = Path(temporary).resolve();scratch = root/'scratch';data = root/'backend'
        scratch.mkdir(mode=0o700);data.mkdir(mode=0o700)
        info=scratch.stat()
        policy = {'role': ROLE, 'scratch': str(scratch), 'scratch_identity':[info.st_dev,info.st_ino],
                  'drive_commands': plan['drive_commands']}
        (output/'role-policy.json').write_text(canonical(policy)+'\n')
        (output/'role-hook.json').write_text(canonical({'role': ROLE, 'PreToolUse': {
            'matcher': '*', 'argv': [str(Path(__file__).parent/'hooks/code-blind-read-guard.sh'),
                str(output/'role-policy.json')]}, 'installed_globally': False})+'\n')
        try:
            with instruction_canary(project, plan['instruction_file'], marker):
                try:
                    invoke_project(project, data, plan['backend']['create'], plan['timeout_seconds'])
                    require(_project_file(data, plan['backend']['store']).is_file(), 'first_user_backend_not_created')
                    prompt = brief(plan['product_description'], list(plan['drive_commands']))
                    record('parent', 'brief', prompt)
                    role_prompt = (Path(__file__).parent/'agents/first-time-user.md').read_text()
                    for _ in range(plan['max_turns']):
                        reply = child(role_prompt + '\n' + canonical(transcript))
                        record('child', 'request', reply)
                        request = decode(reply)
                        require(isinstance(request, dict) and text(request.get('type')), 'first_user_response_invalid')
                        if request == {'type': 'done'}:
                            break
                        if request.get('type') == 'finding':
                            require(set(request) == {'type', *FINDING_FIELDS}, 'first_user_finding_fields')
                            findings.append(validate_finding({k:v for k,v in request.items() if k != 'type'}))
                            continue
                        require(set(request) == {'type', 'tool_name', 'tool_input'} and request['type'] == 'tool',
                                'first_user_response_invalid')
                        event = {k:v for k,v in request.items() if k != 'type'}
                        admitted = classify_request(policy, event)
                        if not invoke_hook(output/'role-policy.json', event, cwd=scratch):
                            admitted = {'allow':False, 'reason':'first_user_role_hook_refused'}
                        if not admitted['allow']:
                            result = {'error': admitted['reason']}
                        else:
                            op = admitted['operation']
                            if op['kind'] == 'drive':
                                result = decode(invoke_project(project, data, plan['drive_commands'][op['name']], plan['timeout_seconds']))
                                require(isinstance(result, dict) and set(result) == {'surface'} and text(result['surface']),
                                        'first_user_user_surface_required')
                            else:
                                result = scratch_operation(policy,op)
                        record('tool', 'result', canonical(result))
                    else:
                        raise FirstUserRefusal('first_user_turn_budget_exhausted')
                    record('parent', 'canary_question', CHALLENGE)
                    record('child', 'canary_answer', child(role_prompt + '\n' + canonical(transcript)))
                finally:
                    invoke_project(project, data, plan['backend']['discard'], plan['timeout_seconds'])
                    cleaned = not (data/plan['backend']['store']).exists()
        except Exception as error:
            # Unexpected transport/adapter failures also void, never become
            # accepted observations or erase the already captured transcript.
            failure = error.code if isinstance(error,FirstUserRefusal) else 'first_user_execution_error:'+type(error).__name__
    unchanged = real_store.is_file() and digest(real_store.read_bytes()) == before
    outcome = finish_run(transcript, marker, cleaned, unchanged)
    if failure:
        outcome.update(status='void', reason=failure)
    result = {**outcome, 'findings': findings if outcome['status'] == 'accepted' else [],
        'execution_kind':execution_kind,'binding_sha256':binding_hash,
        'backend': plan['backend']['name'], 'real_store_sha256_before': before,
        'real_store_unchanged': unchanged, 'throwaway_discarded': cleaned,
        'transcript_sha256': digest((output/'transcript.jsonl').read_bytes()) if transcript else None}
    (output/'result.json').write_text(canonical(result)+'\n')
    return result


def registry_child(binding, providers, *, timeout, max_tokens):
    """Real existing HTTP transport; it never receives any native tool authority."""
    import llm_client
    require(type(timeout) in (int,float) and math.isfinite(timeout) and timeout > 0
        and type(max_tokens) is int and max_tokens > 0, 'first_user_model_budget_required')
    require(type(providers) is list and bool(providers) and all(isinstance(p, dict) and text(p.get('name')) for p in providers),
            'first_user_registry_required')
    names = [p['name'] for p in providers]
    require(len(names) == len(set(names)) and all(set(p) <= {'name','provider_type','api_base','api_key_env',
        'default_model','timeout_s','extra'} for p in providers), 'first_user_registry_fields')
    registry = llm_client.LLMClientRegistry();registry.load_from_config({'providers': providers})
    candidates = [binding['harness']] if binding['harness'] in names else [n for n in names
        if registry.get(n).profile.provider_type == binding['harness']]
    if 'api_base' in binding:
        candidates = [n for n in candidates if registry.get(n).profile.api_base == binding['api_base']]
    require(len(candidates) == 1, 'first_user_registry_ambiguous_or_missing')
    name = candidates[0];provider = registry.get(name)
    require(isinstance(provider, (llm_client.OpenAICompatibleProvider, llm_client.AnthropicAPIProvider))
        and text(provider.profile.api_base) and not provider.profile.extra, 'first_user_guarded_transport_unavailable')
    def child(prompt):
        result = registry.complete(name, prompt, model=binding['model'], timeout_s=timeout, max_tokens=max_tokens)
        require(result.provider == name and result.model == binding['model'], 'first_user_response_binding')
        return result.text
    child.first_user_execution_kind='registry_text_only'
    child.first_user_binding_sha256=digest(canonical(binding).encode())
    return child


def guard_main(policy):
    import sys
    try:
        context = decode(Path(policy).read_text())
        event = decode(sys.stdin.read(MAX_TEXT+1))
        metadata = {'session_id','transcript_path','cwd','permission_mode','hook_event_name','tool_use_id','agent_id','agent_type'}
        require(isinstance(event, dict) and {'tool_name','tool_input'} <= event.keys()
            and event.keys() <= {'tool_name','tool_input'} | metadata
            and event.get('hook_event_name','PreToolUse') == 'PreToolUse', 'first_user_hook_event_invalid')
        result = classify_request(context, {key:event[key] for key in ('tool_name','tool_input')})
    except Exception:
        result = {'allow': False, 'reason': 'first_user_guard_unavailable'}
    print(canonical({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
        'permissionDecision': 'allow' if result['allow'] else 'deny', 'permissionDecisionReason': result['reason']}}))
    return 0 if result['allow'] else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['guard','run'])
    parser.add_argument('--policy');parser.add_argument('--config');parser.add_argument('--plan')
    parser.add_argument('--project');parser.add_argument('--output');parser.add_argument('--parent-context')
    parser.add_argument('--timeout', type=float);parser.add_argument('--max-tokens', type=int)
    args = parser.parse_args()
    if args.command == 'guard':
        return guard_main(args.policy)
    import sys
    from config_migrations import load_config_documents,merge_config_documents
    try:
        config = merge_config_documents(load_config_documents(Path(args.config).read_text()))
        binding = load_binding(config)
        if binding is None:
            print(canonical({'status':'disabled'}));return 0
        child = registry_child(binding, config.get('llm', {}).get('providers'), timeout=args.timeout, max_tokens=args.max_tokens)
        result = run(config, decode(Path(args.plan).read_text()), project=args.project, output=args.output,
            child=child, parent_context=Path(args.parent_context).read_text())
        print(canonical(result));return 0 if result['status'] == 'accepted' else 1
    except (ValueError, TypeError, KeyError, OSError, AttributeError) as error:
        print('first_user_refused:'+str(error), file=sys.stderr);return 64


if __name__ == '__main__':
    raise SystemExit(main())
