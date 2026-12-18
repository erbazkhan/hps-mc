"""!
@file mc_info.py

Record what produced the files in an output directory.

After a job has copied its output files, it writes a record of itself to
<output_dir>/mc_info/<job name>.json and then (re)writes <output_dir>/MC_INFO.md
from all the records found there. Every job of a pool that shares an output
directory therefore leaves the pool's MC_INFO.md up to date, however the jobs
were run (one by one, in parallel, or in a batch system).

The records hold the job parameters, the job script, the hps-mc config, the
components with their command lines, run times and return codes, the output
files and the software that was used. A copy of every distinct job script is
kept in <output_dir>/mc_info/scripts/.

MC_INFO.md can also be rewritten by hand with:  hps-mc-info <output_dir>
"""

import datetime
import getpass
import hashlib
import json
import logging
import os
import socket
import struct
import subprocess
import sys

logger = logging.getLogger("hpsmc.mc_info")

## Name of the record directory inside the output directory
INFO_DIR = 'mc_info'

## Name of the summary file inside the output directory
README = 'MC_INFO.md'

## Config names that are written to the summary (section, name) if present
SOFTWARE_CONFIGS = [('SLIC', 'slic_dir'),
                    ('SLIC', 'detector_dir'),
                    ('JobManager', 'hps_java_bin_jar'),
                    ('JobManager', 'conditions_url'),
                    ('JobManager', 'java_args'),
                    ('ProcessMiniDst', 'minidst_install_dir'),
                    ('HPSTR', 'hpstr_install_dir'),
                    ('HPSTR', 'hpstr_base')]

## Sub-directory of INFO_DIR for the records of failed jobs
FAILED_DIR = 'failed'


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def _hpsmc_build_info(hpsmc_dir):
    """! Commit and date of the hps-mc source that was installed (written by cmake)."""
    path = os.path.join(hpsmc_dir, 'share', 'hpsmc_build_info.json')
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _git_info(path, max_up=4):
    """! Commit, date and local-change flag of the git checkout containing path (looking up to max_up levels up)."""
    d = os.path.abspath(path if os.path.isdir(path) else os.path.dirname(path))
    for _ in range(max_up + 1):
        if os.path.exists(os.path.join(d, '.git')):
            break
        parent = os.path.dirname(d)
        if parent == d:
            return {}
        d = parent
    else:
        return {}
    try:
        def git(*args):
            return subprocess.run(['git', '-C', d] + list(args), capture_output=True, text=True,
                                  timeout=30).stdout.strip()
        commit, date = (git('log', '-1', '--format=%h %cs').split() + [None, None])[:2]
        if not commit:
            return {}
        return {'git_dir': d, 'commit': commit, 'date': date,
                'local_changes': bool(git('status', '--porcelain', '--untracked-files=no'))}
    except Exception:
        return {}


def _md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def _config_value(job, section, name):
    """! A config value of the job, from its components (as configured) or else from the config files."""
    for c in job.components:
        if c.__class__.__name__ == section and getattr(c, name, None):
            return getattr(c, name)
    try:
        if job.job_config.parser.has_option(section, name):
            return job.job_config.parser.get(section, name)
    except Exception:
        pass
    return None


def _hps_java_info(job):
    """! The hps-java jar used by the job: path, md5, Maven version and build time, and the git commit
    of the checkout it was built in (if the jar is still inside it, e.g. <hps-java>/distribution/target/).
    The jar itself holds no commit."""
    jar = _config_value(job, 'JobManager', 'hps_java_bin_jar') or os.environ.get('HPS_JAVA_BIN_JAR')
    if not jar or not os.path.isfile(jar):
        return {}
    info = {'jar': jar}
    try:
        info['md5'] = _md5(jar)
    except Exception:
        pass
    try:
        import zipfile
        with zipfile.ZipFile(jar) as z:
            text = z.read('META-INF/maven/org.hps/hps-distribution/pom.properties').decode('utf-8', errors='replace')
        for line in text.splitlines():
            if line.startswith('version='):
                info['version'] = line.split('=', 1)[1].strip()
            elif line.startswith('#') and not line.startswith('#Generated'):
                info['built'] = line[1:].strip()
    except Exception:
        pass
    git = _git_info(jar)
    if git:
        info['git'] = git
    return info


def _hpstr_info(job):
    """! hpstr install dir and the git commit of its source (hpstr_base), if an HPSTR component ran."""
    if not any(c.__class__.__name__ == 'HPSTR' for c in job.components):
        return {}
    info = {'install_dir': _config_value(job, 'HPSTR', 'hpstr_install_dir'),
            'base': _config_value(job, 'HPSTR', 'hpstr_base')}
    if info['base']:
        git = _git_info(info['base'])
        if git:
            info['git'] = git
    return info


def _file_info(path):
    """! Size and modification time of a file."""
    try:
        st = os.stat(path)
        return {'bytes': st.st_size,
                'modified': datetime.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec='seconds')}
    except OSError:
        return {}


def count_lcio_events(path):
    """! Number of events in an LCIO file, from its SIO record headers (no LCIO library needed).

    Every SIO record starts with: header length, marker 0xabadcafe, options, data length,
    uncompressed length, name length, name (padded to 4 bytes); then the data, padded to 4 bytes.
    @return number of LCEvent records, or None if the file cannot be read as SIO
    """
    n = 0
    try:
        with open(path, 'rb') as f:
            while True:
                head = f.read(24)
                if len(head) == 0:
                    return n
                if len(head) < 24:
                    return None
                head_len, marker, _, data_len, _, name_len = struct.unpack('>iIiiii', head)
                if marker != 0xabadcafe:
                    return None
                name = f.read(name_len).decode('ascii', errors='replace')
                if name == 'LCEvent':
                    n += 1
                f.seek(head_len - 24 - name_len + ((data_len + 3) & ~3), 1)
    except Exception:
        return None


def count_root_entries(path, timeout=120):
    """! Entries of the first TTree in a ROOT file (e.g. a MiniDST), if PyROOT is available."""
    code = ('import ROOT,sys\n'
            'f=ROOT.TFile.Open(sys.argv[1])\n'
            'for k in f.GetListOfKeys():\n'
            '    o=k.ReadObj()\n'
            '    if o.InheritsFrom("TTree"):\n'
            '        print("%s %d" % (o.GetName(), o.GetEntries())); break\n')
    try:
        out = subprocess.run([sys.executable, '-c', code, path], capture_output=True, text=True, timeout=timeout)
        name, entries = out.stdout.split()[-2:]
        return {'tree': name, 'events': int(entries)}
    except Exception:
        return None


def count_events(path):
    """! {'events': N[, 'tree': name]} for LCIO and ROOT files, {} otherwise or if counting failed."""
    if path.endswith('.slcio'):
        n = count_lcio_events(path)
        return {} if n is None else {'events': n}
    if path.endswith('.root'):
        return count_root_entries(path) or {}
    return {}


def _slic_versions(job, timeout=120):
    """! SLIC and Geant4 versions, from 'slic --version' and 'geant4-config --version' in SLIC's environment."""
    for c in job.components:
        slic_dir = getattr(c, 'slic_dir', None)
        if c.name != 'slic' or not slic_dir:
            continue
        env_script = os.path.join(slic_dir, 'bin', 'slic-env.sh')
        cmd = ('source %s >/dev/null 2>&1; slic --version 2>&1 | grep -m1 -o "SLIC [0-9][0-9.]*"; '
               'geant4-config --version 2>/dev/null' % env_script)
        try:
            out = subprocess.run(['bash', '-c', cmd], capture_output=True, text=True, timeout=timeout).stdout.split('\n')
            return {'slic_dir': slic_dir,
                    'slic': out[0].replace('SLIC', '').strip() or None,
                    'geant4': out[1].strip() if len(out) > 1 and out[1].strip() else None}
        except Exception:
            return {'slic_dir': slic_dir}
    return {}


def _job_name(job):
    """! Name of the job's record: job_<id>, else the name of the first output file."""
    if job.job_id is not None:
        return 'job_%s' % str(job.job_id)
    for dest in sorted(job.output_files.values()):
        base = os.path.basename(dest)
        return base.split('.')[0]
    return 'job_%s_%d' % (datetime.datetime.now().strftime('%Y%m%d%H%M%S'), os.getpid())


def _write_atomic(path, text):
    """! Write a file under a temporary name and rename it, so that readers never see half a file."""
    tmp = '%s.tmp.%s.%d' % (path, socket.gethostname(), os.getpid())
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, path)


def write_job_record(job, start_time, stop_time, error=None):
    """! Write the record of a finished job to <output_dir>/mc_info/<job name>.json.

    A failed job (error given) is recorded in <output_dir>/mc_info/failed/<job name>.json instead, without its
    output files (they were not copied, and files of an earlier run may still be there). A successful run
    removes the failed record of the same job, and a failed rerun leaves an earlier successful record alone.

    @param job  the finished hpsmc.job.Job
    @param start_time, stop_time  job start and stop (seconds since the epoch)
    @param error  the exception that stopped the job, or None if it succeeded
    @return path of the record
    """
    info_dir = os.path.join(job.output_dir, INFO_DIR)
    script_dir = os.path.join(info_dir, 'scripts')
    os.makedirs(script_dir, exist_ok=True)

    # keep one copy of each distinct job script, named by its content
    script = {'path': job.script}
    try:
        with open(job.script, 'rb') as f:
            content = f.read()
        md5 = hashlib.md5(content).hexdigest()
        copy = os.path.join(script_dir, '%s_%s.py' % (os.path.basename(job.script).replace('.py', ''), md5[:8]))
        if not os.path.exists(copy):
            _write_atomic(copy, content.decode('utf-8', errors='replace'))
        script.update({'md5': md5, 'copy': os.path.relpath(copy, job.output_dir)})
    except Exception as e:
        logger.warning('Could not copy the job script: %s' % e)

    config = {}
    for section in job.job_config.parser.sections():
        config[section] = dict(job.job_config.parser.items(section))

    components = []
    for c in job.components:
        rec = getattr(c, 'mc_info', {})
        components.append({'name': c.name,
                           'command': rec.get('command', ''),
                           'seconds': rec.get('seconds'),
                           'return_code': rec.get('return_code')})

    outputs = {}
    if error is None:
        for src, dest in job.output_files.items():
            path = os.path.join(job.output_dir, dest)
            outputs[dest] = dict(_file_info(path), source=src, **count_events(path))

    record = {'mc_info_version': 2,
              'job_name': _job_name(job),
              'status': 'ok' if error is None else 'failed',
              'error': None if error is None else str(error),
              'job_id': job.job_id,
              'description': job.description,
              'user': getpass.getuser(),
              'host': socket.gethostname(),
              'start': datetime.datetime.fromtimestamp(start_time).astimezone().isoformat(timespec='seconds'),
              'stop': datetime.datetime.fromtimestamp(stop_time).astimezone().isoformat(timespec='seconds'),
              'seconds': round(stop_time - start_time, 1),
              'run_dir': job.rundir,
              'output_dir': job.output_dir,
              'param_file': job.param_file,
              'params': job.params,
              'script': script,
              'config': config,
              'components': components,
              'outputs': outputs,
              'hpsmc': dict(_hpsmc_build_info(job.hpsmc_dir), install_dir=job.hpsmc_dir),
              'slic': _slic_versions(job),
              'hps_java': _hps_java_info(job),
              'hpstr': _hpstr_info(job),
              'python': sys.version.split()[0]}

    failed_path = os.path.join(info_dir, FAILED_DIR, record['job_name'] + '.json')
    if error is None:
        path = os.path.join(info_dir, record['job_name'] + '.json')
    else:
        os.makedirs(os.path.dirname(failed_path), exist_ok=True)
        path = failed_path
    _write_atomic(path, json.dumps(record, indent=2, sort_keys=False, default=str) + '\n')
    if error is None and os.path.exists(failed_path):
        os.remove(failed_path)
    return path


def _read_records(output_dir, failed=False):
    """! Records of the successful jobs, or with failed=True those in mc_info/failed/."""
    info_dir = os.path.join(output_dir, INFO_DIR)
    if failed:
        info_dir = os.path.join(info_dir, FAILED_DIR)
    records = []
    if not os.path.isdir(info_dir):
        return records
    for name in sorted(os.listdir(info_dir)):
        if not name.endswith('.json'):
            continue
        try:
            with open(os.path.join(info_dir, name)) as f:
                records.append(json.load(f))
        except Exception as e:
            logger.warning('Skipping unreadable record %s: %s' % (name, e))
    return records


def _fmt_value(v):
    if isinstance(v, (dict, list)):
        return '`%s`' % json.dumps(v, sort_keys=True)
    return '`%s`' % str(v)


def _fmt_bytes(n):
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if n < 1024 or unit == 'TB':
            return ('%.1f %s' % (n, unit)) if unit != 'B' else '%d B' % n
        n /= 1024.0


def _fmt_seconds(s):
    if s is None:
        return '-'
    if s < 120:
        return '%.0f s' % s
    if s < 7200:
        return '%.1f min' % (s / 60.0)
    return '%.1f h' % (s / 3600.0)


def _values(records, getter):
    """! Sorted distinct values (as json text) of getter(record) over all records."""
    vals = set()
    for r in records:
        try:
            vals.add(json.dumps(getter(r), sort_keys=True, default=str))
        except Exception:
            vals.add('null')
    return sorted(vals)


def _summarize_varying(name, vals):
    """! One line for a parameter that differs between jobs."""
    parsed = [json.loads(v) for v in vals]
    if all(isinstance(p, (int, float)) and not isinstance(p, bool) for p in parsed):
        return '| `%s` | %d values, %s to %s |' % (name, len(parsed), min(parsed), max(parsed))
    if len(parsed) <= 4:
        return '| `%s` | %s |' % (name, ', '.join(_fmt_value(p) for p in parsed))
    return '| `%s` | %d different values, e.g. %s |' % (name, len(parsed), _fmt_value(parsed[0]))


def make_readme(output_dir):
    """! Text of MC_INFO.md for all records in <output_dir>/mc_info."""
    records = _read_records(output_dir)
    failed = _read_records(output_dir, failed=True)
    out = ['# MC information', '']
    out.append('Written by hps-mc on %s from the %d job record(s) in `%s/`%s.' % (
        _now(), len(records), INFO_DIR,
        ' and %d failed-job record(s) in `%s/%s/`' % (len(failed), INFO_DIR, FAILED_DIR) if failed else ''))
    out.append('Each job rewrites this file when it finishes; to rewrite it by hand: `hps-mc-info %s`.' % output_dir)
    out.append('Jobs that finish at the same moment may each miss the other\'s record here (the records themselves '
               'are kept), so after a batch run `hps-mc-info` once for a complete summary.')
    out.append('')
    if failed:
        out += _failed_section(records, failed)
    if not records:
        out.append('No successful job records found.')
        return '\n'.join(out) + '\n'

    # notes given in the job parameters
    notes = _values(records, lambda r: r['params'].get('notes'))
    notes = [json.loads(n) for n in notes if json.loads(n)]
    if notes:
        out += ['## Notes', '']
        for n in notes:
            out.append(str(n))
            out.append('')

    # overview
    starts = sorted(r['start'] for r in records)
    stops = sorted(r['stop'] for r in records)
    out += ['## Jobs', '',
            '| | |', '|---|---|',
            '| Description | %s |' % ', '.join(json.loads(v) for v in _values(records, lambda r: r['description'])),
            '| Jobs finished | %d |' % len(records),
            '| First start | %s |' % starts[0],
            '| Last finish | %s |' % stops[-1],
            '| Run by | %s |' % ', '.join(json.loads(v) for v in _values(records, lambda r: r['user'])),
            '| Hosts | %s |' % _short_list([json.loads(v) for v in _values(records, lambda r: r['host'])]),
            '| Job time (average, min, max) | %s, %s, %s |' % (
                _fmt_seconds(sum(r['seconds'] for r in records) / len(records)),
                _fmt_seconds(min(r['seconds'] for r in records)),
                _fmt_seconds(max(r['seconds'] for r in records))),
            '']

    # job script
    out += ['## Job script', '']
    for v in _values(records, lambda r: [r['script'].get('path'), r['script'].get('md5'), r['script'].get('copy')]):
        path, md5, copy = json.loads(v)
        n = sum(1 for r in records if r['script'].get('md5') == md5 and r['script'].get('path') == path)
        out.append('- `%s` (%d jobs), copy: `%s`, md5 `%s`' % (path, n, copy, md5))
    out.append('')

    # chain
    out += ['## Steps', '', '| Step | Average time | Non-zero return codes |', '|---|---|---|']
    chains = _values(records, lambda r: [c['name'] for c in r['components']])
    longest = max((json.loads(c) for c in chains), key=len)
    for i, name in enumerate(longest):
        secs = [r['components'][i]['seconds'] for r in records
                if len(r['components']) > i and r['components'][i]['seconds'] is not None]
        codes = [r['components'][i]['return_code'] for r in records
                 if len(r['components']) > i and r['components'][i]['return_code'] not in (0, None)]
        code_txt = '-'
        if codes:
            counts = {}
            for c in codes:
                counts[c] = counts.get(c, 0) + 1
            code_txt = ', '.join('%s in %d job(s)' % (c, n) for c, n in sorted(counts.items(), key=lambda x: str(x[0])))
        out.append('| %d. %s | %s | %s |' % (i + 1, name, _fmt_seconds(sum(secs) / len(secs)) if secs else '-', code_txt))
    if len(chains) > 1:
        out.append('')
        out.append('Not all jobs ran the same steps.')
    out.append('')
    out.append('Command lines of each step are in the job records.')
    out.append('')

    # parameters
    keys = set()
    for r in records:
        keys.update(r['params'].keys())
    keys.discard('notes')
    same, varying = [], []
    for k in sorted(keys):
        vals = _values(records, lambda r, k=k: r['params'].get(k))
        if len(vals) == 1:
            same.append('| `%s` | %s |' % (k, _fmt_value(json.loads(vals[0]))))
        else:
            varying.append(_summarize_varying(k, vals))
    out += ['## Job parameters', '']
    if same:
        out += ['Same in every job:', '', '| Parameter | Value |', '|---|---|'] + same + ['']
    if varying:
        out += ['Different between jobs:', '', '| Parameter | Values |', '|---|---|'] + varying + ['']

    # software and config
    out += ['## Software and configuration', '', '| | |', '|---|---|']
    for v in _values(records, lambda r: [r['hpsmc'].get('install_dir'), r['hpsmc'].get('commit'),
                                         r['hpsmc'].get('date'), r['hpsmc'].get('branch'),
                                         r['hpsmc'].get('local_changes')]):
        d, commit, date, branch, local = json.loads(v)
        txt = '`%s`' % d
        if commit:
            txt += ', commit `%s` (%s%s)' % (commit, date, ', branch %s' % branch if branch else '')
            if local:
                txt += ', with local changes'
        out.append('| hps-mc | %s |' % txt)
    for v in _values(records, lambda r: [r.get('slic', {}).get('slic'), r.get('slic', {}).get('geant4')]):
        slic, g4 = json.loads(v)
        if slic or g4:
            out.append('| SLIC version | SLIC %s, Geant4 %s |' % (slic or '?', g4 or '?'))
    for section, name in SOFTWARE_CONFIGS:
        vals = [json.loads(v) for v in _values(records, lambda r: r['config'].get(section, {}).get(name))]
        vals = [v for v in vals if v]
        if vals:
            out.append('| %s `%s` | %s |' % (section, name, ', '.join('`%s`' % v for v in vals)))
    for v in _values(records, lambda r: r.get('hps_java') or {}):
        hj = json.loads(v)
        if not hj:
            continue
        txt = '`%s`' % hj.get('jar')
        if hj.get('version'):
            txt += ', version %s' % hj['version']
        if hj.get('built'):
            txt += ', built %s' % hj['built']
        git = hj.get('git') or {}
        if git.get('commit'):
            txt += ', from checkout `%s` at commit `%s` (%s)%s' % (
                git.get('git_dir'), git['commit'], git.get('date'),
                ' with local changes' if git.get('local_changes') else '')
        if hj.get('md5'):
            txt += ', md5 `%s`' % hj['md5']
        out.append('| hps-java | %s |' % txt)
    for v in _values(records, lambda r: r.get('hpstr') or {}):
        hp = json.loads(v)
        if not hp:
            continue
        txt = 'install `%s`, source `%s`' % (hp.get('install_dir'), hp.get('base'))
        git = hp.get('git') or {}
        if git.get('commit'):
            txt += ' at commit `%s` (%s)%s' % (git['commit'], git.get('date'),
                                             ' with local changes' if git.get('local_changes') else '')
        out.append('| hpstr | %s |' % txt)
    out.append('| Python | %s |' % ', '.join(json.loads(v) for v in _values(records, lambda r: r['python'])))
    out.append('')
    out.append('The full hps-mc config of each job is in its record.')
    out.append('')

    # outputs
    files = {}
    for r in records:
        for dest, info in r['outputs'].items():
            sub = os.path.dirname(dest) or '.'
            n, size, events, counted = files.get(sub, (0, 0, 0, 0))
            if 'events' in info:
                events += info['events']
                counted += 1
            files[sub] = (n + 1, size + info.get('bytes', 0), events, counted)
    out += ['## Output files', '', '| Directory | Files | Size | Events (average per file) |', '|---|---|---|---|']
    for sub in sorted(files):
        n, size, events, counted = files[sub]
        if counted == 0:
            ev = '-'
        else:
            ev = '{:,} ({:,.0f})'.format(events, events / counted)
            if counted < n:
                ev += ', %d of %d files counted' % (counted, n)
        out.append('| `%s` | %d | %s | %s |' % (sub, n, _fmt_bytes(size), ev))
    out.append('')
    out.append('Events = every event record in the files, including empty bunches added for pile-up (e.g. by FilterBunches). '
               'LCIO files are counted by hps-mc itself; ROOT files only if PyROOT was available to the job.')
    out.append('')

    out += ['## Jobs in detail', '', 'One record per job in `%s/` (parameters, config, command lines, run times, '
            'output files). A job that is rerun replaces its record.' % INFO_DIR, '']
    return '\n'.join(out) + '\n'


def _failed_section(records, failed):
    """! Lines of the 'Failed jobs' section."""
    ok = {r['job_name']: r for r in records}
    out = ['## Failed jobs', '',
           'Their records are in `%s/%s/`; a later successful run of the same job removes its failed record.'
           % (INFO_DIR, FAILED_DIR), '',
           '| Job | Failed at | Last step run | Error | Earlier successful run |', '|---|---|---|---|---|']
    for r in sorted(failed, key=lambda r: r['job_name']):
        ran = [c['name'] for c in r.get('components', []) if c.get('seconds') is not None]
        err = (r.get('error') or '').replace('|', '/').replace('\n', ' ')
        if len(err) > 150:
            err = err[:147] + '...'
        prev = ok.get(r['job_name'])
        out.append('| %s | %s | %s | %s | %s |' % (r['job_name'], r.get('stop'), ran[-1] if ran else '(none)', err,
                                               'yes, kept (finished %s)' % prev['stop'] if prev else 'no'))
    out.append('')
    return out


def _short_list(items, n=6):
    if len(items) <= n:
        return ', '.join(items)
    return '%s and %d more' % (', '.join(items[:n]), len(items) - n)


def write_readme(output_dir):
    """! (Re)write <output_dir>/MC_INFO.md from the job records."""
    path = os.path.join(output_dir, README)
    _write_atomic(path, make_readme(output_dir))
    return path


def update(job, start_time, stop_time, error=None):
    """! Write the job's record and rewrite MC_INFO.md. Problems are logged, never raised.
    @param error  the exception that stopped the job, or None if it succeeded"""
    try:
        record = write_job_record(job, start_time, stop_time, error)
        readme = write_readme(job.output_dir)
        logger.info('Wrote job record %s and %s' % (record, readme))
    except Exception as e:
        logger.warning('Could not write the MC information: %s' % e)


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] in ('-h', '--help'):
        print('usage: hps-mc-info <output_dir>\n\nRewrite <output_dir>/%s from the job records in <output_dir>/%s/.'
              % (README, INFO_DIR))
        sys.exit(0 if len(sys.argv) == 2 else 1)
    print(write_readme(os.path.abspath(sys.argv[1])))
