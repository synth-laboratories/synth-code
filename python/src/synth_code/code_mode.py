"""Run a JavaScript cell inside the ordinary command sandbox.

The launcher only builds argv. All file access, including state, happens in the
child with the approved command's cwd, write grants, network and timeout.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# Keep the bootstrap in the Python package so wheels need no extra data files.
_BOOTSTRAP = r"""
import _codeFs from 'node:fs';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {randomUUID} from 'node:crypto';

const text = value => console.log(typeof value === 'string' ? value : JSON.stringify(value));
const invoke = promisify(execFile);
const tools = Object.freeze({
  read: path => _codeFs.promises.readFile(path, 'utf8'),
  write: (path, data) => _codeFs.promises.writeFile(path, data, 'utf8'),
  async run(argv) {
    if (!Array.isArray(argv) || !argv.length || argv.some(arg => typeof arg !== 'string'))
      throw new TypeError('tools.run expects [program, ...stringArgs]');
    const pending = invoke(argv[0], argv.slice(1), {
      encoding: 'utf8', maxBuffer: 1024 * 1024
    });
    pending.child.stdin.end();
    const {stdout, stderr} = await pending;
    if (stderr) process.stderr.write(stderr);
    return stdout;
  }
});

const stateFile = key => {
  if (typeof key !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(key))
    throw new TypeError('state key must be 1-64 letters, digits, underscores or hyphens');
  return stateRoot + '/' + key + '.json';
};
const limit = 65536;
function load(key) {
  const file = stateFile(key);
  let fd;
  try {
    fd = _codeFs.openSync(file, _codeFs.constants.O_RDONLY | _codeFs.constants.O_NOFOLLOW | _codeFs.constants.O_NONBLOCK);
  } catch (error) {
    if (error.code === 'ENOENT') return undefined;
    throw error;
  }
  try {
    const stat = _codeFs.fstatSync(fd);
    if (!stat.isFile() || stat.size > limit) throw new Error('invalid Code Mode state file');
    const data = Buffer.alloc(stat.size);
    if (_codeFs.readSync(fd, data) !== data.length) throw new Error('short Code Mode state read');
    return JSON.parse(data.toString('utf8'));
  } finally {
    _codeFs.closeSync(fd);
  }
}
function store(key, value) {
  if (!canStore) throw new Error('store requires scratch in writes');
  const file = stateFile(key);
  const json = JSON.stringify(value);
  if (json === undefined || Buffer.byteLength(json) > limit)
    throw new TypeError('store expects JSON up to 65536 bytes');
  _codeFs.mkdirSync(stateRoot, {recursive:true, mode:0o700});
  const temporary = file + '.' + randomUUID();
  _codeFs.writeFileSync(temporary, json, {flag:'wx', mode:0o600});
  _codeFs.renameSync(temporary, file);
}
"""


def program(argv: tuple[str, ...], *, workspace: Path, session: str, writes: tuple[str, ...]) -> list[str]:
    """Expand the reserved argv form only. Never evaluate workspace code here."""
    if argv[0] != "synth-js":
        return list(argv)
    if len(argv) != 2 or not argv[1].strip() or not session:
        raise ValueError("code_mode_source_invalid")
    scope = hashlib.sha256(session.encode()).hexdigest()[:32]
    state = workspace / "scratch" / (".synth-js-" + scope)
    prefix = f"const stateRoot={json.dumps(str(state))}, canStore={json.dumps('scratch' in writes)};\n"
    return ["node", "--input-type=module", "-e", prefix + _BOOTSTRAP + "\n" + argv[1]]
