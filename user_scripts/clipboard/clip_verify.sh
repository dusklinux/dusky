#!/usr/bin/env bash
# Self-contained isolated verification; never alters the live clipboard/history.
set -euo pipefail
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 - "$SCRIPT_DIR" "$@" <<'CLIP_VERIFY_PYTHON'
"""Isolated integration tests and benchmarks. Never use the live history/clipboard."""
import argparse, concurrent.futures, fcntl, hashlib, json, os, sys
from pathlib import Path
import pty, runpy, select, shlex, shutil, signal, socket, statistics, struct, subprocess, tempfile, threading, time, types, zlib
from unittest.mock import patch

ROOT = Path(sys.argv.pop(1)).resolve()
SEP = b'\x1f'


def run(cmd, env, data=None, check=True):
    p = subprocess.run(cmd, env=env, input=data, capture_output=True, timeout=20)
    if check and p.returncode:
        raise AssertionError(f'{cmd}: {p.returncode}: {p.stderr.decode(errors="replace")}')
    return p


def find_companion(*candidates):
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            return path
    return None


class Fixture:
    def __init__(self, script):
        self.temp = tempfile.TemporaryDirectory(prefix='clipboard-audit-')
        self.root = Path(self.temp.name)
        self.script = Path(script).resolve()
        self.env = dict(os.environ)
        for key in list(self.env):
            if key.startswith(('CLIP', 'FZF_', 'KITTY_', 'GHOSTTY_', 'WEZTERM_', 'ALACRITTY_', 'KONSOLE_', 'TMUX', 'STY')):
                self.env.pop(key)
        self.env.pop('TERM_PROGRAM', None)
        self.env.pop('TERMINAL_NAME', None)
        self.env.pop('CONTOUR_VERSION', None)
        for key, name in [('XDG_CONFIG_HOME', 'config'), ('XDG_DATA_HOME', 'data'),
                          ('XDG_CACHE_HOME', 'cache'), ('XDG_RUNTIME_DIR', 'runtime')]:
            path = self.root / name
            path.mkdir(mode=0o700)
            self.env[key] = str(path)
        self.env.update(TERM='xterm-256color', CLIPFZF_IMAGE_BACKEND='symbols',
                        CLIPHIST_MAX_ITEMS='6000', CLIPHIST_MAX_DEDUPE_SEARCH='0')
        self.settings = self.root / 'config/dusky/settings'
        self.settings.mkdir(parents=True)
        self.db = self.root / 'runtime/history.db'
        (self.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{self.db}"\n')
        self.env['CLIPHIST_DB_PATH'] = str(self.db)
        self.state = self.settings / 'clipboard_state'
        self.setstate()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        # Only the clipboard sink and desktop notifications are substituted.
        # cliphist, fzf, image renderers, file, bat, Perl, coreutils are real.
        self.executable('notify-send', '#!/bin/sh\nexit 0\n')
        self.executable('wl-copy', '#!/bin/bash\n[[ ${AUDIT_COPY_FAIL:-0} == 0 ]] || exit 1\nif [[ ${1:-} == --primary ]]; then p=primary; else p=regular; fi\nprintf "%s\\n" "$@" > "$AUDIT_ROOT/$p.args"\ncat > "$AUDIT_ROOT/$p.copy"\n')
        self.executable('fzf', '#!/bin/bash\nexec /usr/bin/fzf --listen="$AUDIT_ROOT/fzf.sock" "$@"\n')
        self.env.update(PATH=str(self.bin) + ':' + os.environ['PATH'], AUDIT_ROOT=str(self.root))
        source = self.script.read_text()
        assert source.endswith('main "$@"\n')
        self.lib = self.root / 'library.sh'
        self.lib.write_text(source.removesuffix('main "$@"\n'))
        self.ui('--list')

    def executable(self, name, text):
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o700)

    def setstate(self, vim=False, layout='right,45%,wrap-word'):
        self.state.write_text(f'VIM_MODE="{str(vim).lower()}"\nPREVIEW_LAYOUT="{layout}"\nPREVIEW_LAST="right,45%,wrap-word"\n')

    def ui(self, *args, check=True, extra=None):
        return run([str(self.script), *args], self.env | (extra or {}), check=check)

    def shell(self, code, *args, check=True, extra=None):
        return run(['bash', '-c', 'source "$1"; shift; init_backend_env; DB_GENERATION=$(stat -L --printf="%d:%i:%w" -- "$CLIPHIST_DB_PATH" 2>/dev/null) || DB_GENERATION=""; export CLIPFZF_DB_GENERATION="$DB_GENERATION"; setup_dirs; ' + code,
                    'audit', str(self.lib), *map(str, args)], self.env | (extra or {}), check=check)

    def store(self, data):
        run(['/usr/bin/cliphist', 'store'], self.env, data)
        return run(['/usr/bin/cliphist', 'list'], self.env).stdout.split(b'\t', 1)[0].decode()

    def items(self):
        return self.ui('--list').stdout.splitlines()

    def selection(self, rows):
        p = self.root / 'selection'
        p.write_bytes(b'\n'.join(rows) + b'\n')
        return str(p)

    def close(self):
        self.temp.cleanup()


class UI:
    def __init__(self, fixture, extra=None):
        self.f = fixture
        self.sock = str(fixture.root / 'fzf.sock')
        Path(self.sock).unlink(missing_ok=True)
        env = fixture.env | (extra or {})
        self.started = time.perf_counter()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, 0x5414, struct.pack('HHHH', 32, 120, 0, 0))
            os.execve(str(fixture.script), [str(fixture.script)], env)
        os.set_blocking(self.fd, False)
        self.output = b''
        self.reading = True
        self.reader = threading.Thread(target=self.read_loop, daemon=True)
        self.reader.start()
        self.wait(lambda s: s.get('totalCount', 0) > 0 and s.get('progress') == 100)
        vim = 'VIM_MODE="true"' in fixture.state.read_text()
        deadline = time.monotonic() + 5
        while True:
            prompt = self.prompt()
            if (('q:quit' in prompt) if vim else prompt == '  '):
                break
            assert time.monotonic() < deadline, f'Bootstrap did not settle: {prompt!r}'
            time.sleep(.002)
        self.ready_ms = (time.perf_counter() - self.started) * 1000

    def read_loop(self):
        while self.reading:
            if select.select([self.fd], [], [], .01)[0]:
                self.drain()

    def drain(self):
        try:
            while True:
                b = os.read(self.fd, 65536)
                if not b:
                    break
                self.output += b
                # Answer terminal position/DA requests without sending actual keys.
                for _ in range(b.count(b'\x1b[6n')):
                    os.write(self.fd, b'\x1b[1;1R')
                if b'\x1b[?2004$p' in b:
                    os.write(self.fd, b'\x1b[?2004;2$y')
        except (BlockingIOError, OSError):
            pass

    def http(self, action=None):
        body = (action or '').encode()
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(.3)
            s.connect(self.sock)
            method = 'POST' if action is not None else 'GET'
            headers = f'Content-Length: {len(body)}\r\n' if action is not None else ''
            s.sendall(f'{method} / HTTP/1.1\r\n{headers}\r\n'.encode() + body)
            data = b''
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        payload = data.split(b'\r\n\r\n', 1)[1]
        return json.loads(payload) if action is None else payload

    def wait(self, predicate, seconds=5):
        deadline = time.monotonic() + seconds
        last = {}
        while time.monotonic() < deadline:
            try:
                last = self.http()
                if predicate(last):
                    return last
            except (OSError, ValueError, IndexError):
                pass
            time.sleep(.002)
        raise AssertionError(f'UI wait failed: {last}; tail={self.output[-600:]!r}')

    def wait_output(self, marker, seconds=5):
        deadline = time.monotonic() + seconds
        while marker not in self.output and time.monotonic() < deadline:
            time.sleep(.005)
        assert marker in self.output, self.output[-500:]

    def env_var(self, name, default=''):
        path = self.f.root / 'env_probe'
        path.unlink(missing_ok=True)
        self.http(f"execute-silent(printf '%s' \"${{{name}-{default}}}\" > \"$AUDIT_ROOT/env_probe\")")
        deadline = time.monotonic() + 3
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(.002)
        return path.read_text()

    def prompt(self):
        return self.env_var('FZF_PROMPT')

    def key(self, key):
        os.write(self.fd, key)
        time.sleep(.2 if key == b'\x1b' else .06)

    def close(self, abort=True):
        if abort:
            try:
                self.http('abort')
            except OSError:
                pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.reading = False
                self.reader.join()
                os.close(self.fd)
                return os.waitstatus_to_exitcode(status)
            time.sleep(.005)
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)
        self.reading = False
        self.reader.join()
        os.close(self.fd)
        raise AssertionError('UI did not exit')


def png():
    def chunk(t, b):
        return struct.pack('!I', len(b)) + t + b + struct.pack('!I', zlib.crc32(t + b))
    raw = b''.join(b'\0' + b''.join(bytes((x * 4, y * 4, 128)) for x in range(64)) for y in range(48))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 64, 48, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


def suite(script):
    f = Fixture(script)
    passed = []

    def ok(name):
        passed.append(name)
        print('PASS', name, flush=True)

    try:
        empty_rows = f.ui('--list').stdout.splitlines()
        assert len(empty_rows) == 1 and b'\x1fempty\x1f' in empty_rows[0] and len(empty_rows[0].split(SEP)) == 5
        ok('empty history 5-field sentinel')

        values = [
            b'alpha no final newline',
            b'beta\n\n',
            'Unicode 界 café 🧑‍💻 नमस्ते'.encode(),
            b'JSON {"x":"quoted"}\tseparated\r\nsecond',
            b'\x00\x01\xffBINARY',
            png(),
            b'escape \x1b]52;c;Zm9v\x07 \x1f end',
            b' ' * 200000 + b'end',
            b'x' * 220000,
        ]
        ids = [f.store(v) for v in values]
        rows = f.items()
        assert len(rows) == len(values)
        assert all(len(r.split(SEP)) == 5 for r in rows)
        for ident, val in zip(ids, values):
            assert run(['cliphist', 'decode'], f.env, (ident + '\t\n').encode()).stdout == val
        ok('real cliphist byte-for-byte roundtrip + 5-field wire format')

        rowmap = {r.split(SEP)[2].decode(): r for r in rows}
        assert rowmap[ids[5]].split(SEP)[1] == b'img'
        assert rowmap[ids[4]].split(SEP)[1] == b'bin'
        assert b'No visual preview' in f.ui('--preview', 'bin', ids[4]).stdout
        ok('list classification and field/control-character isolation')

        for ident in ids:
            row = rowmap[ident]
            kind = row.split(SEP)[1].decode()
            preview = f.ui('--preview', kind, ident, extra={'FZF_PREVIEW_COLUMNS': '48', 'FZF_PREVIEW_LINES': '20'}).stdout
            assert preview
        assert b'truncated' in f.ui('--preview', 'txt', ids[-1]).stdout
        ok('all preview branches and bounded large-text rendering')

        for backend, marker in [('sixels', b'\x1bP'), ('kitty', b'\x1b_G'), ('iterm', b'\x1b]1337;'), ('symbols', b'\x1b['), ('none', b'PNG')]:
            out = f.ui('--preview', 'img', ids[5], extra={'CLIPFZF_IMAGE_BACKEND': backend}).stdout
            assert marker in out and b'No usable' not in out, (backend, out[:100])
        ok('real chafa sixel, kitty, iTerm, symbols and disabled rendering')

        # Ghostty Kitty-graphics purge (preview & help pane) and Alacritty symbols fallback.
        ghostty_txt = f.ui('--preview', 'txt', ids[0], extra={'CLIPFZF_IMAGE_BACKEND': 'auto', 'TERM_PROGRAM': 'ghostty'}).stdout
        ghostty_help = f.ui('--help-pane', extra={'CLIPFZF_IMAGE_BACKEND': 'auto', 'TERM_PROGRAM': 'ghostty'}).stdout
        assert b'\x1b_Ga=d,d=A\x1b\\' in ghostty_txt and b'\x1b_Ga=d,d=A\x1b\\' in ghostty_help
        alacritty_img = f.ui('--preview', 'img', ids[5], extra={'CLIPFZF_IMAGE_BACKEND': 'auto', 'TERM': 'alacritty'}).stdout
        assert b'\x1bP' not in alacritty_img and b'\x1b[' in alacritty_img and b'No usable' not in alacritty_img
        ok('Ghostty Kitty-graphics purge on preview/help and Alacritty symbols fallback')

        # Pure-Bash Matugen theme loading: pretty-printed, minified, and malformed JSON fallback.
        theme_file = f.root / 'config/matugen/generated/dusky_tui.json'
        theme_file.parent.mkdir(parents=True, exist_ok=True)
        theme_file.write_text('{\n  "bg": "#112233",\n  "accent": "#abcdef",\n  "muted": "#445566"\n}\n')
        pretty = f.shell('load_matugen_fzf_theme; printf "%s" "$DUSKY_FZF_COLORS"').stdout.decode()
        assert 'bg:#112233' in pretty and 'prompt:#abcdef' in pretty and 'bg+:#445566' in pretty
        theme_file.write_text('{"bg":"#010203","fg":"#fefefe","error":"#ff0011","warning":"#223344","success":"#556677"}')
        minified = f.shell('load_matugen_fzf_theme; printf "%s" "$DUSKY_FZF_COLORS"').stdout.decode()
        assert 'bg:#010203' in minified and 'fg:#fefefe' in minified and 'hl:#ff0011' in minified and 'pointer:#556677' in minified
        theme_file.write_text('not valid { "bg": "#zzzzzz", "accent": "red" ')
        malformed = f.shell('load_matugen_fzf_theme; printf "%s" "$DUSKY_FZF_COLORS"')
        assert malformed.stderr == b'' and b'bg:#1d100a' in malformed.stdout and b'prompt:#ffb694' in malformed.stdout
        theme_file.unlink()
        ok('pure-Bash Matugen theme loader: pretty, minified, and malformed fallback')

        for ident in ids[:5] + [ids[5]]:
            row = rowmap[ident].decode(errors='replace')
            f.shell('cmd_batch_copy "$1"', row)
            expected = values[ids.index(ident)]
            assert (f.root / 'regular.copy').read_bytes() == expected
            assert (f.root / 'primary.copy').read_bytes() == expected
            if ident in (ids[4], ids[5]):
                mime = run(['file', '--mime-type', '-b', '-'], f.env, expected).stdout.strip()
                assert mime in (f.root / 'regular.args').read_bytes().splitlines()
        ok('single-copy exact bytes and MIME sink for text, binary and image')

        # 0-byte text/pin copy retains text/plain;charset=utf-8 MIME (never inode/x-empty).
        zero_hash = hashlib.blake2b(b'').hexdigest()[:16]
        zero_pin = f.root / 'data/rofi-cliphist/pins' / f'{zero_hash}.pin'
        zero_pin.write_bytes(b'')
        f.ui('--copy', 'pin', zero_hash)
        assert (f.root / 'regular.copy').read_bytes() == b''
        assert b'text/plain;charset=utf-8' in (f.root / 'regular.args').read_bytes().splitlines()
        zero_tmp = f.root / 'zero.txt'
        zero_tmp.write_bytes(b'')
        f.shell('wl_put_text_file "$1"', zero_tmp)
        assert b'text/plain;charset=utf-8' in (f.root / 'regular.args').read_bytes().splitlines()
        zero_pin.unlink()
        ok('0-byte text and pin copy preserves text/plain;charset=utf-8 MIME')

        f.shell('cmd_batch_copy "$@"', rowmap[ids[0]].decode(), rowmap[ids[1]].decode())
        assert (f.root / 'regular.copy').read_bytes() == values[0] + b'\n' + values[1]
        ok('multi-copy joins only at required newline boundary')

        previous = (f.root / 'regular.copy').read_bytes()
        result = f.shell('cmd_batch_copy "$@"', rowmap[ids[0]].decode(), 'missing\x1ftxt\x1f999999', check=False)
        assert result.returncode and (f.root / 'regular.copy').read_bytes() == previous
        assert f.shell('cmd_batch_copy "$1"', rowmap[ids[0]].decode(), check=False, extra={'AUDIT_COPY_FAIL': '1'}).returncode
        ok('decode/copy failure does not publish partial clipboard')

        select = f.selection([rowmap[ids[0]], rowmap[ids[1]]])
        f.ui('--batch-pin', select)
        pins = [r for r in f.items() if r.split(SEP)[1] == b'pin']
        assert len(pins) == 2 and all(len(r.split(SEP)) == 5 for r in pins)
        f.ui('--batch-pin', f.selection([pins[0]]))
        assert len([r for r in f.items() if r.split(SEP)[1] == b'pin']) == 1
        ok('pin exact payload, order and unpin')

        unusual = f.root / 'hash\\path\n.txt'
        unusual.write_bytes(values[0])
        digest = f.shell('generate_hash_file "$1"', unusual).stdout
        assert digest == hashlib.blake2b(values[0]).hexdigest()[:16].encode()
        geom_sess = f.root / f'runtime/cliphist-fzf/session.{os.getpid()}.dec0'
        geom_sess.mkdir(parents=True)
        f.ui('--capture-size', extra={'CLIPFZF_SESSION': str(geom_sess), 'FZF_PREVIEW_COLUMNS': '048',
                                      'FZF_COLUMNS': '0120', 'FZF_PREVIEW_LINES': '024', 'FZF_LINES': '032'})
        assert (geom_sess / 'preview_size').read_text().strip() == '48 120 24 32'
        shutil.rmtree(geom_sess)
        ok('pin hashes ignore filename escaping; geometry capture uses base-10 decimal')

        f.setstate()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: f.ui('--toggle-vim'), range(40)))
        assert b'VIM_MODE="false"' in f.state.read_bytes()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: f.ui('--resize-preview', 'left'), range(20)))
        assert b'right,90%' in f.state.read_bytes()
        ok('60 concurrent state mutations: no lost toggles, bounded resize')

        f.setstate()
        f.ui('--move-preview', 'hidden')
        assert b'PREVIEW_LAYOUT="hidden"' in f.state.read_bytes()
        f.ui('--move-preview', 'hidden')
        assert b'PREVIEW_LAYOUT="right,45%,wrap-word"' in f.state.read_bytes()
        marker = f.root / 'injected'
        f.state.write_text(f'VIM_MODE="$(touch {marker})"\nPREVIEW_LAYOUT="garbage"\n')
        f.ui('--vim-init')
        assert not marker.exists()
        ok('hidden pane restores layout; state input never executes shell')

        f.setstate()
        u = UI(f)
        try:
            u.wait(lambda s: s['totalCount'] == 10)
            u.key(b'alpha')
            u.wait(lambda s: s['query'] == 'alpha' and s['matchCount'] >= 1)
            u.key(b'\x1bm')
            assert 'q:quit' in u.prompt()
            u.key(b'/')
            assert 'q:quit' not in u.prompt()
            u.key(b'\x1b')
            assert 'q:quit' in u.prompt()
            u.key(b'\x1bOP')
            time.sleep(.05)
            u.wait_output(b'KEYBINDINGS')
            u.key(b'\x1bOP')
            u.key(b'\x1bv')
            assert b'PREVIEW_LAYOUT="hidden"' in f.state.read_bytes()
            u.key(b'\x1bv')
            u.key(b'\x1bl')
            u.key(b'\x1b[1;3D')
            assert b'right,50%' in f.state.read_bytes()
            u.key(b'\x12')
            u.wait(lambda s: not s['reading'] and s['progress'] == 100 and s['totalCount'] == 10)
        finally:
            assert u.close() == 0
        ok('real fzf PTY: typing, Vim toggle/search/Esc, F1, hide/show/move/resize, reload, exit')

        f.setstate(vim=True)
        u = UI(f)
        try:
            assert 'q:quit' in u.prompt()
            u.key(b'j')
            assert u.http()['query'] == ''
            u.key('z界 !'.encode())
            u.key(bytes([127, 23, 25]))
            u.key(b'\x1b[200~pasted text\x1b[201~')
            assert u.http()['query'] == ''
            u.key(b'/alpha')
            u.wait(lambda s: s['query'] == 'alpha')
        finally:
            assert u.close() == 0
        ok('persisted Vim startup accepts motion and enters search')

        for vim in (False, True):
            f.setstate(vim=vim)
            u = UI(f)
            try:
                assert ('q:quit' in u.prompt()) == vim
                expected = {kind: sum(r.split(SEP)[1] == kind for r in rows)
                            for kind in (b'txt', b'img', b'pin', b'bin')}
                expected[b'pin'] = 1
                for key, kind in ((b't', b'txt'), (b'i', b'img'), (b'p', b'pin'), (b'b', b'bin')):
                    u.key(b'\x1b' + key)
                    u.wait(lambda s: s['matchCount'] == expected[kind])
                    assert ('q:quit' in u.prompt()) == vim
                    # A reload must retain the active filter in either mode.
                    u.key(b'\x12')
                    u.wait(lambda s: not s['reading'] and s['progress'] == 100 and s['matchCount'] == expected[kind] and s['totalCount'] == 10)
                u.key(b'\x1bx')
                u.wait(lambda s: s['query'] == '' and s['matchCount'] == 10)
                if vim:
                    u.key(b'/')
                u.key(b'alpha')
                u.wait(lambda s: s['query'] == 'alpha' and s['matchCount'] >= 1)
                u.key(b'\x01Z')
                u.wait(lambda s: s['query'] == 'Zalpha')
                u.key(b'\x04')
                u.wait(lambda s: s['query'] == 'Zlpha')
                u.key(b'\x15')
                u.wait(lambda s: s['query'] == 'lpha')
                if vim:
                    u.key(b'\x1b')
                    u.key(b'\x1bi')
                    u.wait(lambda s: s['matchCount'] == 1)
                    u.key(b'\x01')
                    u.wait(lambda s: len(s['selected']) == 1)
                    u.key(b'j')
                    assert u.http()['query'] == '^󰋩 '
                    u.key(b'/')
                    u.key(b'\x15')
                    u.wait(lambda s: s['query'] == '' and s['matchCount'] == 10)
                    u.key(bytes([27]))
                    u.key(b'g')
                    u.wait(lambda s: s['position'] == 0)
                    u.key(bytes([4]))
                    u.wait(lambda s: s['position'] > 0)
                    u.key(bytes([21]))
                    u.wait(lambda s: s['position'] == 0)
            finally:
                assert u.close() == 0
        ok('standard and Vim prefix-anchored filters/reset/reload; search Ctrl-A/D/U; normal Ctrl-A selection')

        f.setstate()
        alpha_count = sum(b'alpha' in row.split(SEP)[0] for row in f.items())
        u = UI(f)
        try:
            u.http('change-query(alpha)+wait')
            u.wait(lambda s: s['matchCount'] == alpha_count and s['query'] == 'alpha' and s['progress'] == 100)
            u.key(b'\r')
            closing = u
            u = None
            assert closing.close(abort=False) == 0
        finally:
            if u:
                u.close()
        assert (f.root / 'regular.copy').read_bytes() == values[0]
        ok('real fzf Enter selection reaches copy sink unchanged')

        # Exact default search, cursor snap-to-top (no --track hijack), opt-in 'fuzzy history tie-breaking, Alt-R raw mode, and filter isolation.
        f.ui('--wipe')
        for pin in (f.root / 'data/rofi-cliphist/pins').glob('*.pin'):
            pin.unlink()
        old_fuzzy = f.store(b'older fuzzy_target_omega')
        new_fuzzy = f.store(b'newer fuzzy_target_omega')
        icon_text = f.store('plain note mentioning 󰋩 inside'.encode())
        img_only = f.store(png())
        f.setstate()
        u = UI(f)
        try:
            u.wait(lambda s: s['totalCount'] == 4)
            # Clean Field 1 without row-number prefixes: '1' must not match digit-free text entries.
            u.http('change-query(1)+wait')
            u.wait(lambda s: s['query'] == '1' and s['progress'] == 100 and s['matchCount'] == 0)
            # Default --exact search must NEVER match scattered characters across an unrelated clip.
            u.http('change-query(fztgo)+wait')
            u.wait(lambda s: s['query'] == 'fztgo' and s['progress'] == 100 and s['matchCount'] == 0)
            # Opt-in fuzzy ('term) matches both entries and ranks the newer entry first via --scheme=history tiebreak=index.
            u.http("change-query('fztgo)+wait")
            state = u.wait(lambda s: s['query'] == "'fztgo" and s['progress'] == 100 and s['matchCount'] == 2)
            assert state['current']['text'].split('\x1f')[2] == new_fuzzy
            assert old_fuzzy in [m['text'].split('\x1f')[2] for m in state['matches']]
            # Scrolling to an older entry and typing real keystrokes must snap cursor to position 0 (newest match).
            u.http('clear-query+wait+last')
            u.wait(lambda s: s['query'] == '' and s['progress'] == 100 and s['current']['text'].split('\x1f')[2] == old_fuzzy)
            u.key(b'fuzzy_target')
            state = u.wait(lambda s: s['query'] == 'fuzzy_target' and s['progress'] == 100 and s['matchCount'] == 2 and s['position'] == 0)
            assert state['current']['text'].split('\x1f')[2] == new_fuzzy
            # Reloading (Ctrl-R) from an older entry tracks it, auto-clears +t on result-final, and typing snaps back to newest top match.
            u.http('clear-query+wait+last')
            u.wait(lambda s: s['query'] == '' and s['progress'] == 100 and s['current']['text'].split('\x1f')[2] == old_fuzzy)
            u.key(b'\x12')
            u.wait(lambda s: not s['reading'] and s['progress'] == 100 and s['current']['text'].split('\x1f')[2] == old_fuzzy)
            u.key(b'fuzzy_target')
            state = u.wait(lambda s: s['query'] == 'fuzzy_target' and s['progress'] == 100 and s['matchCount'] == 2 and s['position'] == 0)
            assert state['current']['text'].split('\x1f')[2] == new_fuzzy
            # Alt-R toggles raw mode while keeping focus anchored on the matched clip, then toggles back off cleanly.
            assert u.env_var('FZF_RAW', 'UNSET') == 'UNSET'
            u.key(b'\x1br')
            assert u.env_var('FZF_RAW', 'UNSET') == '1'
            assert u.http()['current']['text'].split('\x1f')[2] == new_fuzzy
            u.key(b'\x1br')
            assert u.env_var('FZF_RAW', 'UNSET') == 'UNSET'
            # Preset filters (Alt-T) from an older scrolled entry after Ctrl-R must also clear tracking and snap to position 0.
            u.http('clear-query+wait+last')
            u.wait(lambda s: s['query'] == '' and s['progress'] == 100 and s['current']['text'].split('\x1f')[2] == old_fuzzy)
            u.key(b'\x12')
            u.wait(lambda s: not s['reading'] and s['progress'] == 100 and s['current']['text'].split('\x1f')[2] == old_fuzzy)
            u.key(b'\x1bt')
            state = u.wait(lambda s: s['progress'] == 100 and s['matchCount'] == 3 and s['position'] == 0)
            assert state['current']['text'].split('\x1f')[2] == icon_text
            u.key(b'\x1bx')
            u.wait(lambda s: s['query'] == '' and s['progress'] == 100 and s['matchCount'] == 4 and s['position'] == 0)
            # Icon inside text must not trigger Alt-I image filter, and must remain visible under Alt-T text filter.
            u.key(b'\x1bi')
            state = u.wait(lambda s: s['query'] == '^󰋩 ' and s['progress'] == 100 and s['matchCount'] == 1)
            assert state['current']['text'].split('\x1f')[2] == img_only
            u.key(b'\x1bt')
            state = u.wait(lambda s: s['progress'] == 100 and s['matchCount'] == 3)
            matched_ids = {m['text'].split('\x1f')[2] for m in state['matches']}
            assert icon_text in matched_ids and img_only not in matched_ids
        finally:
            assert u.close() == 0
        ok("exact default search, cursor snap-to-top, opt-in 'fuzzy tie-breaking, Alt-R raw mode, and filter isolation")

        # Wipe banner auto-restore (CLIPFZF_WIPE_ARM_SECONDS=1) and Ctrl-R reload disarm.
        f.setstate()
        u = UI(f, extra={'CLIPFZF_WIPE_ARM_SECONDS': '1'})
        try:
            u.wait(lambda s: s['totalCount'] == 4)
            u.key(b'\x1bw')
            assert 'WIPE THE ENTIRE HISTORY' in u.env_var('FZF_BORDER_LABEL')
            sessions = list((f.root / 'runtime/cliphist-fzf').glob('session.*'))
            assert len(sessions) == 1 and (sessions[0] / 'wipe_armed').exists()
            deadline = time.monotonic() + 3.5
            while time.monotonic() < deadline:
                if 'WIPE THE ENTIRE HISTORY' not in u.env_var('FZF_BORDER_LABEL') and not (sessions[0] / 'wipe_armed').exists():
                    break
                time.sleep(.05)
            assert 'WIPE THE ENTIRE HISTORY' not in u.env_var('FZF_BORDER_LABEL')
            assert not (sessions[0] / 'wipe_armed').exists()
            # Arm again, then Ctrl-R must immediately disarm so a subsequent Alt-W only re-arms (no wipe).
            u.key(b'\x1bw')
            assert (sessions[0] / 'wipe_armed').exists()
            u.key(b'\x12')
            deadline = time.monotonic() + 3
            while (sessions[0] / 'wipe_armed').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            assert not (sessions[0] / 'wipe_armed').exists()
            assert 'WIPE THE ENTIRE HISTORY' not in u.env_var('FZF_BORDER_LABEL')
            u.key(b'\x1bw')
            assert (sessions[0] / 'wipe_armed').exists()
            assert len(f.items()) == 4
        finally:
            assert u.close() == 0
        ok('wipe confirmation auto-restores after timeout and disarms on Ctrl-R reload')

        # Deletion and confirmed wipe against fixture only.
        re_rows = f.items()
        re_map = {r.split(SEP)[2].decode(): r for r in re_rows}
        f.ui('--batch-pin', f.selection([re_map[old_fuzzy]]))
        f.ui('--batch-delete', f.selection([re_map[old_fuzzy], re_map[old_fuzzy], re_map[new_fuzzy]]))
        assert old_fuzzy not in [r.split(SEP)[2].decode() for r in f.items() if r.split(SEP)[1] != b'pin']
        ok('batch deletion de-duplicates IDs and removes selected histories')

        f.ui('--wipe')
        assert not f.db.exists()
        assert all(r.split(SEP)[1] == b'pin' for r in f.items())
        f.ui('--prune-cache')
        assert not list((f.root / 'runtime/cliphist-fzf').glob('*.img'))
        assert not list((f.root / 'runtime/cliphist-fzf').glob('session.*'))
        assert not list(f.root.rglob('.clipfzf-*'))
        ok('wipe unlinks DB while preserving pins; cache/session/temp cleanup')
        return len(passed)
    finally:
        f.close()


def benchmark(scripts, count):
    fixtures = [Fixture(s) for s in scripts]
    results = {str(s): {'list_ms': [], 'open_ready_ms': [], 'text_preview_ms': []} for s in scripts}
    try:
        for f in fixtures:
            # Representative current max-items; no real clipboard data is read.
            for i in range(750):
                f.store(f'entry {i:04d} synthetic clipboard words 界 café'.encode())
            f.setstate(vim=True)
        for i in range(count + 3):
            for f in (fixtures if i % 2 else fixtures[::-1]):
                r = results[str(f.script)]
                t = time.perf_counter()
                f.ui('--list')
                elapsed = (time.perf_counter() - t) * 1000
                u = UI(f)
                ready = u.ready_ms
                assert u.close() == 0
                t = time.perf_counter()
                f.ui('--preview', 'txt', '750', extra={'FZF_PREVIEW_COLUMNS': '55'})
                prev = (time.perf_counter() - t) * 1000
                if i >= 3:
                    r['list_ms'].append(elapsed)
                    r['open_ready_ms'].append(ready)
                    r['text_preview_ms'].append(prev)
        summary = {s: {k: {'median': round(statistics.median(v), 3),
                           'p95': round(sorted(v)[int(.95 * (len(v) - 1))], 3),
                           'n': len(v)} for k, v in metrics.items()}
                   for s, metrics in results.items()}
        print(json.dumps({'summary': summary, 'samples': results}, indent=2))
    finally:
        for f in fixtures:
            f.close()


def stress():
    f = Fixture(ROOT / 'terminal_clipboard.sh')
    try:
        for i in range(1200):
            f.store(f'stress-{i:04d} words 界'.encode())
        rows = f.items()
        assert len(rows) == 1200
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda i: f.ui('--list') if i % 4 == 0 else f.ui('--preview', 'txt', str(i % 1200 + 1)), range(240)))
        assert all(p.returncode == 0 and p.stdout for p in results)
        print('PASS 1200-entry database: 240 concurrent real list/text preview operations')

        ident = f.store(png())
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: f.ui('--preview', 'img', ident), range(72)))
        assert all(b'No usable' not in p.stdout and b'Failed' not in p.stdout for p in results)
        cached = list((f.root / 'runtime/cliphist-fzf').glob('*.img'))
        assert len(cached) == 1 and cached[0].read_bytes() == png()
        print('PASS 72 simultaneous image previews: one complete cache payload')

        f.ui('--wipe')
        new_id = f.store(b'new generation')
        assert b'new generation' in f.ui('--preview', 'txt', new_id).stdout
        assert b'Failed to decode image' in f.ui('--preview', 'img', ident).stdout
        print('PASS wipe/repopulate invalidates old cached image')

        f.ui('--wipe')
        image_id = f.store(png())
        f.ui('--preview', 'img', image_id)
        other = f.root / 'runtime/other.db'
        run(['cliphist', 'store'], f.env | {'CLIPHIST_DB_PATH': str(other)}, b'other db plain text')
        (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{other}"\n')
        assert b'other db plain text' in f.ui('--preview', 'txt', '1').stdout
        assert b'Failed to decode image' in f.ui('--preview', 'img', '1').stdout
        (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        print('PASS switching database path prevents same-ID cache collisions')

        bad = f.root / 'runtime/bad.db'
        bad.write_bytes(b'not a bolt database')
        (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{bad}"\n')
        assert b'backend unavailable' in f.ui('--list').stdout
        (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        for typ in ['txt', 'img', 'bin', 'pin']:
            assert f.ui('--preview', typ, '../../escape', check=False).returncode == 1
        print('PASS corrupt backend and invalid IDs fail without traversal')

        image_row = [r for r in f.items() if r.split(SEP)[1] == b'img'][0]
        selection = f.selection([image_row, b'bad\x1ftxt\x1f18446744073709551616'])
        assert f.ui('--batch-delete', selection, check=False).returncode == 1
        assert image_row.split(SEP)[2] in [r.split(SEP)[2] for r in f.items()]
        print('PASS failed bulk deletion rolls back real cliphist transaction')

        f.setstate()
        u = UI(f)
        try:
            u.key(b'\x1bw')
            assert any(r.split(SEP)[1] == b'img' for r in f.items())
            u.key(b'\x1bw')
            u.wait(lambda s: '\x1fempty\x1f' in s.get('current', {}).get('text', ''))
        finally:
            assert u.close() == 0
        print('PASS actual Alt-W twice: first press arms, second wipes fixture')

        for i in range(80):
            f.store(f'delete-me-{i}'.encode())
        f.setstate()
        u = UI(f)
        try:
            u.http('select-all')
            u.wait(lambda s: len(s['selected']) == 80)
            u.key(b'\x1bd')
            u.wait(lambda s: '\x1fempty\x1f' in s.get('current', {}).get('text', ''))
        finally:
            assert u.close() == 0
        print('PASS actual Alt-D deletes 80 selected records and reloads empty state')

        f.store(b'pin via keyboard')
        f.setstate()
        u = UI(f)
        try:
            u.key(b'\x1ba')
            u.wait(lambda s: s['totalCount'] == 2)
            u.key(b'\x1bp')
            u.wait(lambda s: s['matchCount'] == 1)
            u.key(b'\x1bx')
            u.wait(lambda s: s['matchCount'] == 2)
            u.key(b'\x1bi')
            u.wait(lambda s: s['matchCount'] == 0)
            u.key(b'\x1bt')
            u.wait(lambda s: s['matchCount'] == 1)
            u.key(b'\x1bb')
            u.wait(lambda s: s['matchCount'] == 0)
        finally:
            assert u.close() == 0
        print('PASS actual pin binding and text/image/pin/binary/reset filters')

        # Steady-state geometry capture fast path + drag resize persistence.
        sess = f.root / f'runtime/cliphist-fzf/session.{os.getpid()}.geometry'
        sess.mkdir()
        env = {'CLIPFZF_SESSION': str(sess), 'FZF_COLUMNS': '120', 'FZF_LINES': '32',
               'FZF_PREVIEW_COLUMNS': '50', 'FZF_PREVIEW_LINES': '28'}
        f.setstate()
        f.ui('--capture-size', extra=env)
        size_file = sess / 'preview_size'
        st_before = size_file.stat()
        time.sleep(.015)
        f.ui('--capture-size', extra=env)
        st_same = size_file.stat()
        assert (st_same.st_ino, st_same.st_mtime_ns) == (st_before.st_ino, st_before.st_mtime_ns)
        f.ui('--capture-size', extra=env | {'FZF_PREVIEW_COLUMNS': '62'})
        assert size_file.stat().st_ino != st_before.st_ino
        f.shell('persist_drag_resize', extra=env)
        assert b'right,55%' in f.state.read_bytes()
        shutil.rmtree(sess)
        print('PASS steady-state geometry fast-path skips writes; drag delta persists 10pp growth')

        exotic = f.root / "space ' [x] $path; menu.sh"
        shutil.copy2(f.script, exotic)
        f.script = exotic
        f.setstate()
        u = UI(f)
        try:
            u.key(b'\x1bm')
            assert 'q:quit' in u.prompt()
            u.key(b'\x1bOP')
            u.wait_output(b'KEYBINDINGS')
        finally:
            assert u.close() == 0
        assert not list(f.root.rglob('.clipfzf-*'))
        assert not list((f.root / 'runtime/cliphist-fzf').glob('session.*'))
        print('PASS exotic script path, callback quoting, and no leaked sessions/temps')
    finally:
        f.close()


def daemon():
    f = Fixture(ROOT / 'terminal_clipboard.sh')
    p = None
    p2 = None
    try:
        child = f.root / 'fake-child.py'
        child.write_text('''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
p = Path(os.environ['AUDIT_ROOT']) / ('child-' + str(os.getpid()))
p.write_text(json.dumps({'pid': os.getpid(), 'args': sys.argv[1:], 'db': os.environ.get('CLIPHIST_DB_PATH'), 'mode': oct(os.umask(0))}))
while True:
    time.sleep(1)
''')
        child.chmod(0o700)
        source = (ROOT / 'dusky_clipboard_daemon.sh').read_text()
        source = source.replace('/usr/bin/wl-paste', str(child)).replace('/usr/bin/wl-clip-persist', str(child))
        script = f.root / 'daemon.sh'
        script.write_text(source)
        log = open(f.root / 'daemon.log', 'w+')
        p = subprocess.Popen(['bash', str(script)], env=f.env | {'WAYLAND_DISPLAY': 'audit-no-socket'},
                             stdout=log, stderr=log, start_new_session=True)

        def live(prefix='child-'):
            records = []
            for file in f.root.glob(prefix + '*'):
                try:
                    obj = json.loads(file.read_text())
                    stat = Path(f'/proc/{obj["pid"]}/stat').read_text().split(') ', 1)[1].split()[0]
                    if stat not in ('Z', 'X', 'x'):
                        records.append(obj)
                except (OSError, ValueError):
                    pass
            return records

        def waitfor(proc, fn, log_path):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if fn():
                    return
                assert proc.poll() is None, log_path.read_text()
                time.sleep(.01)
            raise AssertionError(f'daemon wait timeout: {live()}; log={log_path.read_text()}')

        waitfor(p, lambda: len(live()) == 3, f.root / 'daemon.log')
        assert all(x['mode'] == '0o77' and x['db'] == str(f.db) for x in live())
        persist = [x['pid'] for x in live() if '--clipboard' in x['args']][0]
        original_pids = {x['pid'] for x in live()}
        marker = f.root / 'should-not-execute'
        for i in range(12):
            db = f.root / f'runtime/reload-{i}.db'
            (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{db}"\ntouch {marker}\n')
            os.kill(p.pid, signal.SIGHUP)
            time.sleep(.01)
            assert {x['pid'] for x in live()} == original_pids
            assert [x['pid'] for x in live() if '--clipboard' in x['args']] == [persist]
        assert not marker.exists()
        print('PASS daemon 12 HUP reloads: all three children retained, no config execution, private umask')

        victim = [x['pid'] for x in live() if '--type' in x['args']][0]
        os.kill(victim, signal.SIGKILL)
        assert p.wait(timeout=5) == 1
        p = None
        time.sleep(.1)
        assert not live()
        log.flush()
        log.seek(0)
        out = log.read()
        assert 'status=137' in out and f'pid={victim}' in out
        print('PASS daemon child crash: cleanup, failure exit and identifying journal diagnostic')
        print(out.strip())

        # SIGKILL escalation on SIGTERM-ignoring child within bounded ~1s teardown.
        stubborn = f.root / 'stubborn-child.py'
        stubborn.write_text('''#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
p = Path(os.environ['AUDIT_ROOT']) / ('stubborn-' + str(os.getpid()))
p.write_text(json.dumps({'pid': os.getpid(), 'args': sys.argv[1:]}))
while True:
    time.sleep(1)
''')
        stubborn.chmod(0o700)
        source2 = (ROOT / 'dusky_clipboard_daemon.sh').read_text()
        source2 = source2.replace('/usr/bin/wl-paste', str(child)).replace('/usr/bin/wl-clip-persist', str(stubborn))
        script2 = f.root / 'daemon-stubborn.sh'
        script2.write_text(source2)
        log2 = open(f.root / 'daemon2.log', 'w+')
        p2 = subprocess.Popen(['bash', str(script2)], env=f.env | {'WAYLAND_DISPLAY': 'audit-no-socket'},
                              stdout=log2, stderr=log2, start_new_session=True)
        waitfor(p2, lambda: len(live('stubborn-')) == 1 and len(live('child-')) == 2, f.root / 'daemon2.log')
        stubborn_pid = live('stubborn-')[0]['pid']
        t0 = time.monotonic()
        os.kill(p2.pid, signal.SIGTERM)
        rc = p2.wait(timeout=4)
        elapsed = time.monotonic() - t0
        p2 = None
        assert rc == 0 and 0.9 <= elapsed < 2.8, (rc, elapsed)
        assert not live('stubborn-') and not Path(f'/proc/{stubborn_pid}').exists()
        print(f'PASS daemon SIGKILL escalation killed SIGTERM-ignoring child in {elapsed:.2f}s')
    finally:
        for proc in (p, p2):
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
        f.close()


def persistence(*, combined=False):
    """Real switching CLI + real store callbacks; Wayland/systemd are isolated."""
    script = find_companion(ROOT.parent / 'arch_setup_scripts/scripts/390_clipboard_persistance.py')
    if script is None:
        print('SKIP persistence: 390_clipboard_persistance.py not found')
        return
    f = Fixture(ROOT / 'terminal_clipboard.sh')
    process = None
    try:
        f.env.pop('HYPRLAND_INSTANCE_SIGNATURE', None)
        f.db = f.root / 'runtime/cliphist.db'
        f.env['CLIPHIST_DB_PATH'] = str(f.db)
        (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        (f.settings / 'clipboard_persistance').write_text('false\n')
        disk = f.root / 'cache/cliphist/db'
        for kind in ('text', 'image'):
            (f.root / ('queue-' + kind)).mkdir()
        (f.root / 'current-text').write_bytes(b'initial-selection')
        watcher = r"""import os,sys,time,subprocess
from pathlib import Path
root=Path(os.environ['AUDIT_ROOT'])
args=sys.argv[1:];kind=args[args.index('--type')+1];cmd=args[args.index('--watch')+1:]
def store(path):
    state_file=path.with_suffix('.state')
    state=state_file.read_text() if state_file.exists() else 'data'
    result=subprocess.run(cmd,input=path.read_bytes(),env=os.environ|{'CLIPBOARD_STATE':state},capture_output=True)
    if result.returncode:
        (root/'callback-errors').write_bytes(result.stderr)
        sys.exit(result.returncode)
initial=root/('current-'+kind)
if initial.exists():store(initial)
(root/('ready-'+kind)).write_text(str(os.getpid()))
seen=set()
while True:
    for item in sorted((root/('queue-'+kind)).glob('*.data')):
        if item.name not in seen:
            store(item);seen.add(item.name);item.with_suffix('.done').touch()
    time.sleep(.002)
"""
        f.executable('wl-paste', '#!/bin/bash\nexec -a wl-paste /usr/bin/python3 -c ' + shlex.quote(watcher) + ' "$@"\n')
        f.executable('wl-clip-persist', "#!/bin/bash\nexec -a wl-clip-persist /usr/bin/python3 -c 'import time; time.sleep(3600)' \"$@\"\n")
        control = r"""#!/usr/bin/python3
import os,sys
from pathlib import Path
root=Path(os.environ['AUDIT_ROOT']);args=sys.argv[1:]
if (root/'offline-bus').exists():
    print('Failed to connect to bus: No medium found',file=sys.stderr);sys.exit(1)
if args[:2]==['--user','show']:
    if (root/'health-once').exists():
        (root/'health-once').unlink();print('LoadState=loaded\nActiveState=inactive\nMainPID=0')
    else:print('LoadState=loaded\nActiveState=active\nMainPID='+ (root/'main-pid').read_text())
elif args[:2]==['--user','set-environment']:
    if (root/'fail-once').exists():
        (root/'fail-once').unlink();print('injected environment failure',file=sys.stderr);sys.exit(1)
    if (root/'fail-health-after-set').exists():
        (root/'fail-health-after-set').unlink();(root/'health-once').touch()
    (root/'session-env').write_text(args[2])
else:
    print('Unexpected service action: '+repr(args),file=sys.stderr);sys.exit(9)
"""
        f.executable('systemctl', control)
        f.executable('dbus-update-activation-environment', '#!/bin/sh\nexit 0\n')
        source = (ROOT / 'dusky_clipboard_daemon.sh').read_text()
        source = source.replace('/usr/bin/wl-paste', str(f.bin / 'wl-paste')).replace('/usr/bin/wl-clip-persist', str(f.bin / 'wl-clip-persist'))
        source = source.replace('SELF=$(realpath -e -- "${BASH_SOURCE[0]}")', 'SELF=' + shlex.quote(str((ROOT / 'dusky_clipboard_daemon.sh').resolve())))
        daemon_copy = f.root / 'supervisor.sh'
        daemon_copy.write_text(source)
        log = open(f.root / 'supervisor.log', 'w+')
        process = subprocess.Popen(['bash', str(daemon_copy)], env=f.env | {'WAYLAND_DISPLAY': 'isolated'},
                                   stdout=log, stderr=log, start_new_session=True)
        (f.root / 'main-pid').write_text(str(process.pid))

        def wait_for(fn, seconds=8):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if fn():
                    return
                assert process.poll() is None, (f.root / 'supervisor.log').read_text()
                assert not (f.root / 'callback-errors').exists(), (f.root / 'callback-errors').read_bytes()
                time.sleep(.005)
            raise AssertionError('persistence test timed out')

        wait_for(lambda: all((f.root / ('ready-' + k)).exists() for k in ('text', 'image')))

        def switch(mode, *extra, check=True):
            return run([str(script), '--' + mode, '--quiet', *extra], f.env, check=check)

        def payloads(db):
            if not db.exists():
                return []
            env = f.env | {'CLIPHIST_DB_PATH': str(db)}
            ids = [r.split(b'\t', 1)[0] for r in run(['cliphist', 'list'], env).stdout.splitlines()]
            return [run(['cliphist', 'decode'], env, i + b'\t\n').stdout for i in ids]

        def emit(kind, n, data, state='data'):
            path = f.root / ('queue-' + kind) / f'{n:05d}.data'
            path.with_suffix('.state').write_text(state)
            temp = path.with_suffix('.tmp')
            temp.write_bytes(data)
            temp.replace(path)
            return path.with_suffix('.done')

        main_before = process.pid
        children_before = Path(f'/proc/{main_before}/task/{main_before}/children').read_text().split()
        assert payloads(f.db) == [b'initial-selection']
        assert run([str(script), '--status'], f.env).stdout.strip() == b'ram'
        switch('disk')
        assert run([str(script), '--status'], f.env).stdout.strip() == b'disk'
        assert run([str(script), '--status', '--migrate'], f.env, check=False).returncode != 0
        assert payloads(disk) == [] and payloads(f.db) == [b'initial-selection']
        done = emit('text', 0, b'copied-in-disk', 'sensitive')
        wait_for(done.exists)
        done = emit('image', 0, png(), 'sensitive')
        wait_for(done.exists)
        assert b'copied-in-disk' in payloads(disk) and png() in payloads(disk)
        switch('ram')
        assert run([str(script), '--status'], f.env).stdout.strip() == b'ram'
        assert b'copied-in-disk' not in payloads(f.db) and png() not in payloads(f.db)
        done = emit('text', 1, b'copied-in-ram', 'sensitive')
        wait_for(done.exists)
        done = emit('image', 1, png(), 'sensitive')
        wait_for(done.exists)
        assert b'copied-in-ram' in payloads(f.db) and b'copied-in-ram' not in payloads(disk)
        assert png() in payloads(f.db)
        print('PASS persistence: --status + sensitive text/image routing to RAM/disk without re-importing old selection')

        # Offline switching (no systemd user bus): updates files cleanly and --status reflects new mode.
        offline_flag = f.root / 'offline-bus'
        offline_flag.touch()
        try:
            res = run([str(script), '--disk'], f.env)
            assert b'no systemd user session' in res.stdout
            assert run([str(script), '--status'], f.env).stdout.strip() == b'disk'
            res = run([str(script), '--ram'], f.env)
            assert b'no systemd user session' in res.stdout
            assert run([str(script), '--status'], f.env).stdout.strip() == b'ram'
        finally:
            offline_flag.unlink(missing_ok=True)
        print('PASS offline switching without systemd user bus updates settings and --status cleanly')

        lock = f.settings / '.clipboard_backend.lock'
        with open(lock, 'r+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            callback = subprocess.Popen([str(ROOT / 'dusky_clipboard_daemon.sh'), '--store'],
                                        env=f.env | {'CLIPBOARD_STATE': 'sensitive'},
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            callback.stdin.write(b'queued-copy')
            callback.stdin.close()
            callback.stdin = None
            time.sleep(.08)
            assert callback.poll() is None
            (f.settings / 'cliphist_db_env').write_text(f'CLIPHIST_DB_PATH="{disk}"\n')
        _, error = callback.communicate(timeout=5)
        assert callback.returncode == 0, error
        assert b'queued-copy' in payloads(disk) and b'queued-copy' not in payloads(f.db)
        print('PASS store callback waits for switch lock and reads destination after acquiring it')

        values = [b'no-final-newline', b'trailing-newlines\n\n',
                  'Unicode 界 café 🧑‍💻 नमस्ते'.encode(), b'\x00\xffbinary\x00',
                  b'large-' + b'x' * 220000, png()]
        for mode, db in [('ram', f.db), ('disk', disk)]:
            switch(mode)
            for state in ('data', 'sensitive'):
                for value in values:
                    run([str(ROOT / 'dusky_clipboard_daemon.sh'), '--store'],
                        f.env | {'CLIPBOARD_STATE': state}, value)
                    assert payloads(db)[0] == value, (mode, state, value[:40])
        print('PASS data/sensitive exact-byte roundtrips in RAM/disk: Unicode, newlines, NUL, binary, 220KB and PNG')

        state_paths = [f.settings / 'cliphist_db_env', f.settings / 'clipboard_persistance']
        for failure in ['fail-once', 'fail-health-after-set']:
            switch('ram')
            before = [p.read_bytes() for p in state_paths]
            (f.root / failure).touch()
            result = switch('disk', check=False)
            assert result.returncode == 1 and b'previous configuration restored' in result.stderr
            assert [p.read_bytes() for p in state_paths] == before
            assert (f.root / 'session-env').read_text() == 'CLIPHIST_DB_PATH=' + str(f.db)
        print('PASS failed environment update and service-health change roll back both settings and session path')

        original_ram = set(payloads(f.db))
        original_disk = set(payloads(disk))
        copy_count, switch_count = (400, 200) if combined else (100, 80)
        expected = {f'concurrent-copy-{i:03d}'.encode() for i in range(copy_count)}
        selector = find_companion(ROOT.parent / 'arch_setup_scripts/scripts/460_switch_clipboard.sh')
        rofi_frontend = find_companion(ROOT.parent / 'rofi/rofi_clipboard.sh')

        def produce():
            completions = []
            for i, data in enumerate(sorted(expected)):
                completions.append(emit('text', i + 10, data, 'sensitive' if i % 2 else 'data'))
                time.sleep(.002)
            for done in completions:
                wait_for(done.exists, seconds=20)

        def frontend_switches():
            for i in range(256):
                run([str(selector), '--rofi' if i % 2 else '--terminal', '--force'], f.env)

        def vim_updates():
            for _ in range(256):
                f.ui('--toggle-vim')

        def rofi_lists():
            for _ in range(32):
                out = run([str(rofi_frontend)], f.env).stdout
                assert b'\0data\x1f' in out and b'\0no-custom\x1ftrue' in out

        settings_before = f.state.read_text()
        state_lock = f.settings / '.clipboard_state.lock'
        state_lock.touch(exist_ok=True)
        state_inode = state_lock.stat().st_ino
        with concurrent.futures.ThreadPoolExecutor(max_workers=8 if combined else 5) as pool:
            jobs = [pool.submit(produce)]
            if combined:
                jobs.append(pool.submit(vim_updates))
                if selector is not None:
                    jobs.append(pool.submit(frontend_switches))
                if rofi_frontend is not None:
                    jobs.append(pool.submit(rofi_lists))
            jobs += [pool.submit(switch, 'ram' if i % 2 else 'disk') for i in range(switch_count)]
            for job in jobs:
                job.result(timeout=90 if combined else 30)
        ram = set(payloads(f.db))
        disc = set(payloads(disk))
        assert expected <= ram | disc and not (expected & ram & disc)
        assert original_ram <= ram and original_disk <= disc
        assert Path(f'/proc/{main_before}/task/{main_before}/children').read_text().split() == children_before
        if combined:
            after = f.state.read_text()
            for line in settings_before.splitlines():
                assert line in after.splitlines()
            if selector is not None:
                assert sum(line in ('True', 'False') for line in after.splitlines()) == 1
            assert state_lock.stat().st_ino == state_inode
            assert not list(f.settings.glob('.clipboard-mode.*'))
            assert not list((f.root / 'cache/rofi-cliphist/thumbs').glob('.menu.*'))
            print('PASS combined stress: 200 storage switches, 400 mixed data/sensitive copies, concurrent UI/frontend updates; no lost payloads or watcher restarts')
        else:
            print('PASS 80 concurrent switches + 100 mixed data/sensitive copies: no lost copies, cross-database duplicates, or watcher restarts')

        for state in ('clear', 'nil', '', 'unknown', None):
            env = f.env.copy()
            env.pop('CLIPBOARD_STATE', None)
            if state is not None:
                env['CLIPBOARD_STATE'] = state
            run([str(ROOT / 'dusky_clipboard_daemon.sh'), '--store'], env, b'must-not-store')
        assert set(payloads(f.db)) == ram and set(payloads(disk)) == disc
        print('PASS clear/nil/empty/unset/unknown states neither store nor delete history')

        switch('ram')
        before = [p.read_bytes() for p in state_paths]
        result = switch('disk', '--migrate', check=False)
        assert result.returncode == 1 and b'destination already exists' in result.stderr
        assert [p.read_bytes() for p in state_paths] == before and set(payloads(disk)) == disc
        old_disk = f.root / 'old-disk.db'
        disk.rename(old_disk)
        switch('disk', '--migrate')
        assert set(payloads(disk)) == ram and set(payloads(old_disk)) == disc
        assert stat_mode(disk) == 0o600
        print('PASS migration preserves original database; existing destination refused; new destination verified byte-for-byte')

        switch('ram')
        before = [p.read_bytes() for p in state_paths]
        disk.rename(f.root / 'migrated-disk.db')
        disk.write_bytes(b'corrupt database')
        assert switch('disk', check=False).returncode == 1
        assert [p.read_bytes() for p in state_paths] == before
        print('PASS corrupt destination rejected before changing active backend')

        module = types.ModuleType('persistence_under_test')
        module.__file__ = str(script)
        with patch.dict(os.environ, f.env):
            exec(compile(script.read_text(), str(script), 'exec'), module.__dict__)
        with open(lock, 'r+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                with module.locked(lock, timeout=.05):
                    raise AssertionError('lock unexpectedly acquired')
            except module.SwitchError:
                pass
        with patch.object(module, 'service_state', return_value=None), patch.object(module, 'update_launch_environments'):
            with patch.dict(os.environ, f.env):
                module.switch('ram')
        print('PASS bounded lock timeout and configuration-only switch while service is stopped')

        before = [p.read_bytes() for p in state_paths]
        original_write = module.write_atomic
        calls = 0

        def interrupted_write(path, data):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('injected disk write failure')
            original_write(path, data)

        disk.unlink()
        with patch.dict(os.environ, f.env), patch.object(module, 'write_atomic', side_effect=interrupted_write):
            try:
                module.switch('disk')
                raise AssertionError('write failure ignored')
            except module.SwitchError as exc:
                assert 'previous configuration restored' in str(exc)
        assert [p.read_bytes() for p in state_paths] == before
        print('PASS write failure between settings publications restores previous configuration')

        snapshot = f.root / 'cache/locked-snapshot.db'
        with open(f.db, 'r+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(module.migrate_snapshot, f.db, snapshot)
                time.sleep(.08)
                assert not future.done()
                fcntl.flock(handle, fcntl.LOCK_UN)
                future.result(timeout=6)
        assert set(payloads(snapshot)) == ram
        print('PASS migration waits for real Bolt file lock and publishes a complete snapshot')

        assert process.poll() is None
        assert not list(f.settings.glob('.clipboard-*'))
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        f.close()


def integration():
    """Cross-frontend tests with real databases and isolated desktop sinks."""
    f = Fixture(ROOT / 'terminal_clipboard.sh')
    children = []
    try:
        home = Path.home()
        envfile = f.settings / 'cliphist_db_env'
        zshrc = find_companion(home / '.zshrc', ROOT / '.zshrc')
        hypr_env_lua = find_companion(home / '.config/hypr/source/environment_variables.lua')
        hypr_auto_lua = find_companion(home / '.config/hypr/source/autostart.lua')
        persist_script = find_companion(ROOT.parent / 'arch_setup_scripts/scripts/390_clipboard_persistance.py')
        daemon_source = (ROOT / 'dusky_clipboard_daemon.sh').read_text().split('# A watcher starts')[0]

        zsource = None
        if zshrc is not None:
            zraw = zshrc.read_text()
            if '_dusky_clipboard_env() {' in zraw and 'add-zsh-hook precmd _dusky_clipboard_env' in zraw:
                start = zraw.index('_dusky_clipboard_env() {')
                end = zraw.index('add-zsh-hook precmd _dusky_clipboard_env', start)
                zsource = zraw[start:end + len('add-zsh-hook precmd _dusky_clipboard_env')]
        else:
            print('SKIP zsh loader parity: ~/.zshrc not present in this environment')

        module = None
        if persist_script is not None:
            with patch.dict(os.environ, f.env):
                module = runpy.run_path(str(persist_script))

        fallback = str(f.root / 'cache/cliphist/db')
        literal = str(f.root / 'literal $name `data` space/db')
        cases = [
            ('', fallback),
            ('CLIPHIST_DB_PATH=relative\n', fallback),
            (f'export CLIPHIST_DB_PATH="{literal}" # data\n', literal),
            (f"CLIPHIST_DB_PATH='{literal}'\nCLIPHIST_DB_PATH=relative\n", literal),
            (f'CLIPHIST_DB_PATH={f.db} # comment\nCLIPHIST_DB_PATH="/unclosed\n', str(f.db)),
        ]
        for content, expected in cases:
            envfile.write_text(content)
            assert f.ui('--backend').stdout.decode().strip() == expected
            assert run(['bash', '-c', daemon_source + '\nload_env; printf "%s" "$CLIPHIST_DB_PATH"'], f.env).stdout.decode() == expected
            if zsource is not None and shutil.which('zsh'):
                assert run(['zsh', '-f', '-c', zsource + '\n_dusky_clipboard_env; printf "%s" "$CLIPHIST_DB_PATH"'], f.env).stdout.decode() == expected
            if hypr_env_lua is not None and shutil.which('lua'):
                lua = 'hl={on=function() end,env=function(k,v) if k=="CLIPHIST_DB_PATH" then io.write(v) end end}; dofile(arg[1])'
                assert run(['lua', '-e', lua, '--', str(hypr_env_lua)], f.env).stdout.decode() == expected
            if module is not None:
                with patch.dict(os.environ, f.env):
                    assert str(module['current_db']()) == expected

        if hypr_env_lua is not None and hypr_auto_lua is not None and shutil.which('lua'):
            lua = 'hl={on=function() end,env=function(k,v) if k:match("^XDG_.*_HOME$") then io.write(k,"=",v,"\\n") end end}; dofile(arg[1])'
            roots = run(['lua', '-e', lua, '--', str(hypr_env_lua)], f.env).stdout.decode().splitlines()
            for key in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME'):
                assert key + '=' + f.env[key] in roots
            lua = 'hl={on=function(n,f) if n=="hyprland.start" then f() end end,exec_cmd=function(c) io.write(c,"\\n") end}; dofile(arg[1])'
            startup = run(['lua', '-e', lua, '--', str(hypr_auto_lua)], f.env).stdout.decode().splitlines()[0]
            f.executable('systemctl', '#!/bin/bash\n printf "%s\\n" "$*" >> "$AUDIT_ROOT/startup-log"\n')
            f.executable('dbus-update-activation-environment', '#!/bin/sh\nexit 1\n')
            run(['bash', '-c', startup], f.env)
            log = (f.root / 'startup-log').read_text().splitlines()
            assert len(log) == 2 and 'import-environment' in log[0] and log[1] == '--user start hyprland-session.target'
            for key in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'PATH', 'CLIPHIST_DB_PATH'):
                assert key in log[0].split()
        else:
            print('SKIP Hyprland source Lua checks: ~/.config/hypr/source/*.lua or lua unavailable')

        if zsource is not None and shutil.which('zsh'):
            envfile.write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
            hook = zsource + '\nprintf \'CLIPHIST_DB_PATH="%s"\\n\' "$AUDIT_ROOT/new.db" > "$XDG_CONFIG_HOME/dusky/settings/cliphist_db_env"; for hook in $precmd_functions; do "$hook" || exit; done; printf "%s" "$CLIPHIST_DB_PATH"'
            assert run(['zsh', '-f', '-c', hook], f.env).stdout.decode() == str(f.root / 'new.db')
        envfile.write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        print('PASS menu, daemon, switcher, and available zsh/Hyprland loaders agree')

        f.db = f.root / 'runtime/cliphist.db'
        f.env['CLIPHIST_DB_PATH'] = str(f.db)
        envfile.write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        payload = b'exact text\n\n'
        ident = f.store(payload)
        row = next(r for r in f.items() if r.split(SEP)[2].decode() == ident)
        fields = row.split(SEP)
        assert len(fields) == 5
        db, generation = map(bytes.decode, fields[3:5])
        other = f.root / 'cache/cliphist/db'
        other.parent.mkdir(parents=True, exist_ok=True)
        run(['/usr/bin/cliphist', 'store'], f.env | {'CLIPHIST_DB_PATH': str(other)}, b'other backend')
        f.setstate(vim=True)
        u = UI(f)
        try:
            u.wait_output(b'[RAM]')
            u.key(b'\x01')
            u.wait(lambda s: len(s['selected']) == 1)
            offset = len(u.output)
            envfile.write_text(f'CLIPHIST_DB_PATH="{other}"\n')
            u.key(b'\x12')
            u.wait(lambda s: len(s['selected']) == 0 and s['matchCount'] == 1)
            deadline = time.monotonic() + 5
            while b'[DISK]' not in u.output[offset:] and time.monotonic() < deadline:
                time.sleep(.005)
            assert b'[DISK]' in u.output[offset:]
        finally:
            u.close()
        print('PASS live fzf reload follows RAM/disk switches, updates label and drops stale selections')

        for args in [('--copy', 'txt', ident, db, generation), ('--decode', ident, db, generation),
                     ('--batch-pin', f.selection([row])), ('--batch-delete', f.selection([row])), ('--wipe', db, generation)]:
            assert f.ui(*args, check=False).returncode != 0, args
        assert run(['/usr/bin/cliphist', 'list'], f.env | {'CLIPHIST_DB_PATH': str(other)}).stdout
        assert not (f.root / 'regular.copy').exists()

        # In-place cmd_wipe unlinks the regular DB file, rotating DB_GENERATION on recreate.
        envfile.write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        f.ui('--wipe', db, generation)
        assert not f.db.exists()
        replacement = f.store(b'reused ID')
        assert replacement == ident, (replacement, ident)
        assert f.ui('--copy', 'txt', ident, db, generation, check=False).returncode != 0
        assert f.ui('--decode', ident, db, generation, check=False).returncode != 0
        assert f.ui('--batch-pin', f.selection([row]), check=False).returncode != 0
        assert f.ui('--batch-delete', f.selection([row]), check=False).returncode != 0
        assert f.ui('--wipe', db, generation, check=False).returncode != 0
        assert b'Clipboard history changed' in f.ui('--preview', 'txt', ident, db, generation).stdout
        print('PASS in-place wipe unlinks DB, rotates generation, and rejects reused-ID stale selections')

        binary = b'x' * 700 + b'\0tail'
        bid = f.store(binary)
        brow = next(r for r in f.items() if r.split(SEP)[2].decode() == bid)
        bf = list(map(bytes.decode, brow.split(SEP)))
        f.ui('--copy', bf[1], bid, *bf[3:5])
        assert (f.root / 'regular.copy').read_bytes() == binary
        assert b'text/plain' not in (f.root / 'regular.args').read_bytes()
        f.ui('--batch-pin', f.selection([brow]), check=False)
        assert not list((f.root / 'data/rofi-cliphist/pins').glob('*.pin'))
        text_id = f.store(payload)
        text_row = next(r for r in f.items() if r.split(SEP)[2].decode() == text_id)
        f.shell('cmd_batch_copy "$@"', brow.decode(), text_row.decode())
        assert (f.root / 'regular.copy').read_bytes() == payload
        assert b'text/plain' in (f.root / 'regular.args').read_bytes()
        print('PASS truncated binary preserves bytes/MIME, cannot become a text pin or contaminate merged text')

        rofi = find_companion(ROOT.parent / 'rofi/rofi_clipboard.sh')
        if rofi is not None:
            tid = f.store(payload)
            f.store(png())

            def menu(extra=None, action=False):
                return run([str(rofi)] + (['selected'] if action else []), f.env | (extra or {}), check=False)

            output = menu().stdout
            context = next(line.split(SEP, 1)[1].decode() for line in output.splitlines() if line.startswith(b'\0data' + SEP))
            assert b'\0no-custom\x1ftrue' in output
            assert b'\0info\x1ftxt:' + tid.encode() in output
            thumbs = list((f.root / 'cache/rofi-cliphist/thumbs').glob('*.png'))
            assert thumbs and all(t.read_bytes().startswith(b'\x89PNG\r\n\x1a\n') for t in thumbs)
            f.store(b'new unrelated text')
            menu()
            assert list((f.root / 'cache/rofi-cliphist/thumbs').glob('*.png')) == thumbs
            stale = f.root / 'cache/rofi-cliphist/thumbs/stale.png'
            stale.write_bytes(b'stale')
            os.utime(stale, (time.time() - 90000,) * 2)
            menu()
            assert not stale.exists()
            state = {'ROFI_RETV': '1', 'ROFI_INFO': 'txt:' + tid, 'ROFI_DATA': context}
            assert menu(state, True).returncode == 0
            assert (f.root / 'regular.copy').read_bytes() == payload
            menu(state | {'ROFI_RETV': '10'}, True)
            pins = list((f.root / 'data/rofi-cliphist/pins').glob('*.pin'))
            assert len(pins) == 1 and pins[0].read_bytes() == payload
            assert pins[0].stem == hashlib.blake2b(payload).hexdigest()[:16], pins[0].stem
            pinstate = state | {'ROFI_INFO': 'pin:' + pins[0].stem}
            assert menu(pinstate, True).returncode == 0
            assert (f.root / 'regular.copy').read_bytes() == payload
            menu(pinstate | {'ROFI_RETV': '11'}, True)
            assert not pins[0].exists()
            menu(state | {'ROFI_RETV': '11'}, True)
            assert all(r.split(SEP)[2].decode() != tid for r in f.items())
            envfile.write_text(f'CLIPHIST_DB_PATH="{other}"\n')
            before = (f.root / 'regular.copy').read_bytes()
            assert menu(state, True).returncode != 0
            assert (f.root / 'regular.copy').read_bytes() == before
            assert not list((f.root / 'cache/rofi-cliphist/thumbs').glob('.menu.*'))
            print('PASS Rofi protocol, PNG thumbnails, exact newline copying, shared pins and stale-token rejection')
        else:
            print('SKIP Rofi frontend protocol tests: rofi_clipboard.sh not present')

        envfile.write_text(f'CLIPHIST_DB_PATH="{f.db}"\n')
        f.executable('wl-copy', '#!/bin/bash\ncat >/dev/null\n(exec >/dev/null 2>&1; sleep 30) &\nprintf "%s\\n" "$!" >> "$AUDIT_ROOT/owners"\n')
        fresh = next(r.split(SEP) for r in f.items() if r.split(SEP)[1] == b'txt')
        f.ui('--copy', *map(bytes.decode, [fresh[1], fresh[2], fresh[3], fresh[4]]))
        children = list(map(int, (f.root / 'owners').read_text().splitlines()))
        assert len(children) == 2
        with open(f.settings / '.clipboard_backend.lock', 'r+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for pid in children:
                for fd in Path(f'/proc/{pid}/fd').iterdir():
                    try:
                        assert '.clipboard_backend.lock' not in os.readlink(fd)
                    except FileNotFoundError:
                        pass
        print('PASS long-lived clipboard owners do not retain backend locks')
    finally:
        for pid in children:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        f.close()


def frontend():
    """Frontend preference, Lua consumer, settings lock and reload failures."""
    switcher = find_companion(ROOT.parent / 'arch_setup_scripts/scripts/460_switch_clipboard.sh')
    if switcher is None:
        print('SKIP frontend: 460_switch_clipboard.sh not found')
        return
    f = Fixture(ROOT / 'terminal_clipboard.sh')
    try:
        f.env.pop('HYPRLAND_INSTANCE_SIGNATURE', None)

        def call(*args, extra=None, check=True):
            return run([str(switcher), *args], f.env | (extra or {}), check=check)

        keybinds_path = find_companion(Path.home() / '.config/hypr/source/keybinds.lua')
        lua = None
        if keybinds_path is not None and shutil.which('lua'):
            keys = keybinds_path.read_text()
            if 'local clipboard_config_home' in keys:
                begin = keys.index('local clipboard_config_home')
                block = keys[begin:keys.index('\n\nhl.bind(', begin)]
                lua = 'dusky_scripts=os.getenv("HOME").."/user_scripts/"; hl={bind=function(k,v) io.write((type(v)=="function" or (type(v)=="string" and v:find("terminal_clipboard",1,true))) and "terminal" or "rofi") end,dsp={exec_cmd=function(s) return s end}}; ' + block
        else:
            print('SKIP keybinds.lua consumer check: ~/.config/hypr/source/keybinds.lua or lua unavailable')

        settings = b'# False means Rofi; True means Terminal\nVIM_MODE="true"\nPREVIEW_LAYOUT="right,65%,wrap"\nPREVIEW_LAST="right,65%,wrap"\nCUSTOM="False is literal data"\n'
        for markers, expected in [(b'', b'terminal'), (b'False\n', b'rofi'),
                                  (b'False\n True \n', b'terminal'),
                                  (b'True\r\n False\t\r\n', b'rofi')]:
            f.state.write_bytes(markers + settings)
            before = (f.state.read_bytes(), f.state.stat().st_mtime_ns)
            assert call('--status').stdout.strip() == expected
            if lua is not None:
                assert run(['lua', '-e', lua], f.env).stdout == expected
            assert (f.state.read_bytes(), f.state.stat().st_mtime_ns) == before
        missing = f.root / 'absent config'
        assert call('--status', extra={'XDG_CONFIG_HOME': str(missing)}).stdout == b'terminal\n'
        assert not missing.exists()
        print('PASS frontend status and available Lua consumer agree; status is read-only')

        f.executable('hyprctl', '#!/bin/bash\nprintf "%s\\n" "$*" >> "$AUDIT_ROOT/reloads"\nexit "${AUDIT_RELOAD_RC:-0}"\n')
        live = {'HYPRLAND_INSTANCE_SIGNATURE': 'fixture'}
        f.state.write_bytes(settings)
        for mode, marker in [('rofi', b'False'), ('terminal', b'True')]:
            call('--' + mode, extra=live)
            assert f.state.read_bytes() == marker + b'\n' + settings
        assert (f.root / 'reloads').read_text().splitlines() == ['reload config-only'] * 2
        call('--terminal', extra=live)
        assert len((f.root / 'reloads').read_text().splitlines()) == 2
        call('--terminal', '--force', extra=live)
        assert len((f.root / 'reloads').read_text().splitlines()) == 3
        before = f.state.read_bytes()
        for args in [('--terminal', '--rofi'), ('--status', '--force'), ('--unknown',), ()]:
            assert call(*args, check=False).returncode != 0
            assert f.state.read_bytes() == before
        assert call('--help').returncode == 0
        print('PASS frontend switches preserve settings; config-only reload and force; invalid arguments do not mutate state')

        call('--rofi')
        result = call('--terminal', extra=live | {'AUDIT_RELOAD_RC': '1'}, check=False)
        assert result.returncode != 0 and b'Preference saved' in result.stderr
        assert call('--status').stdout == b'terminal\n'
        call('--terminal', '--force', extra=live)
        print('PASS offline preference and reload failure/retry retain consistent saved mode')

        before = f.state.read_bytes()
        f.executable('mv', '#!/bin/sh\nexit 1\n')
        assert call('--rofi', check=False).returncode != 0
        assert f.state.read_bytes() == before and not list(f.settings.glob('.clipboard-mode.*'))
        (f.bin / 'mv').unlink()
        print('PASS failed frontend publication keeps old settings and cleans its temporary file')

        lock = f.settings / '.clipboard_state.lock'
        inode = lock.stat().st_ino
        with open(lock, 'r+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert call('--status').stdout == b'terminal\n'
            start = time.monotonic()
            assert call('--rofi', check=False).returncode != 0
            assert 2.8 < time.monotonic() - start < 5 and f.state.read_bytes() == before
        print('PASS frontend lock timeout is bounded; status remains readable while a writer holds the lock')

        f.executable('hyprctl', '#!/bin/bash\ntrap "" TERM\nprintf "%s" "$$" > "$AUDIT_ROOT/stalled-reload"\nexec sleep 30\n')
        start = time.monotonic()
        result = call('--rofi', extra=live, check=False)
        assert result.returncode != 0 and 4.8 < time.monotonic() - start < 8
        pid = int((f.root / 'stalled-reload').read_text())
        with open(lock, 'r+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = Path(f'/proc/{pid}/stat')
        if proc.exists():
            assert proc.read_text().split(') ', 1)[1].startswith('Z ')
        print('PASS stalled reload is terminated and releases the settings lock within six seconds')

        jobs = [('mode', i) for i in range(64)] + [('vim', i) for i in range(64)]

        def work(job):
            kind, i = job
            return call('--rofi' if i % 2 else '--terminal', '--force') if kind == 'mode' else f.ui('--toggle-vim')

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(work, jobs))
        text = f.state.read_text()
        for line in settings.decode().splitlines():
            assert line in text.splitlines()
        assert sum(line in ('True', 'False') for line in text.splitlines()) == 1
        assert lock.stat().st_ino == inode and not list(f.settings.glob('.clipboard-mode.*'))
        if lua is not None:
            assert call('--status').stdout.strip() == run(['lua', '-e', lua], f.env).stdout
        print('PASS 64 frontend switches + 64 Vim updates preserve every setting and a stable lock inode')
    finally:
        f.close()


def overlay():
    """Isolated 005_hypr_custom_config_setup.py deployment, --force backup, and rollback."""
    script = find_companion(ROOT.parent / 'arch_setup_scripts/scripts/005_hypr_custom_config_setup.py')
    if script is None:
        print('SKIP overlay: 005_hypr_custom_config_setup.py not found')
        return
    defaults_dir = script.resolve().parents[2] / 'hypr/defaults/edit_here'
    if not defaults_dir.is_dir():
        print('SKIP overlay: defaults/edit_here template directory not found')
        return

    with tempfile.TemporaryDirectory(prefix='hypr-overlay-audit-') as tmp:
        root = Path(tmp)
        fake_home = root / 'home'
        cfg_home = root / 'xdg_config'
        fake_home.mkdir(mode=0o700)
        cfg_home.mkdir(mode=0o700)
        env = dict(os.environ)
        env.pop('HYPRLAND_INSTANCE_SIGNATURE', None)
        env.update(HOME=str(fake_home), XDG_CONFIG_HOME=str(cfg_home))

        # 1. Initial offline deployment into isolated XDG_CONFIG_HOME.
        run([sys.executable, str(script)], env)
        hypr_dir = cfg_home / 'hypr'
        main_lua = hypr_dir / 'hyprland.lua'
        loader_lua = hypr_dir / 'edit_here/hyprland.lua'
        source_dir = hypr_dir / 'edit_here/source'
        main_lines = [l.strip() for l in main_lua.read_text().splitlines() if l.strip()]
        assert main_lines[0] == 'require("edit_here.source.default_apps")'
        assert main_lines[-1] == 'require("edit_here.hyprland")'
        assert loader_lua.is_file()
        assert (source_dir / 'autostart.lua').is_file()
        assert (source_dir / 'environment_variables.lua').is_file()
        assert 'CLIPHIST_DB_PATH' in (source_dir / 'environment_variables.lua').read_text()
        print('PASS overlay: initial deployment wires default_apps first, edit_here last, and deploys templates')

        # 2. Normal deploy preserves user edits; targeted --force backs up and regenerates.
        custom_auto = '-- custom user autostart\n'
        (source_dir / 'autostart.lua').write_text(custom_auto)
        run([sys.executable, str(script)], env)
        assert (source_dir / 'autostart.lua').read_text() == custom_auto
        run([sys.executable, str(script), '--force', '--autostart'], env)
        backups = list((source_dir / 'backups').glob('autostart.lua.bak_*'))
        assert len(backups) == 1 and backups[0].read_text() == custom_auto
        assert (source_dir / 'autostart.lua').read_bytes() == (defaults_dir / 'autostart.lua').read_bytes()
        print('PASS overlay: normal deploy preserves user edits; targeted --force backs up and restores template')

        # 3. Full --force stages replacement, backs up edit_here, and regenerates cleanly.
        sentinel_note = source_dir / 'user_note.txt'
        sentinel_note.write_text('keep in backup\n')
        run([sys.executable, str(script), '--force'], env)
        dir_backups = list(hypr_dir.glob('edit_here.bak_*'))
        assert len(dir_backups) == 1
        assert (dir_backups[0] / 'source/user_note.txt').read_text() == 'keep in backup\n'
        assert not sentinel_note.exists()
        print('PASS overlay: full --force stages replacement and preserves prior edit_here backup')

        # 4. Mid-publication failure during full --force rolls back edit_here completely.
        sentinel_rollback = source_dir / 'rollback_marker.txt'
        sentinel_rollback.write_text('must survive rollback\n')
        mod = types.ModuleType('overlay_under_test')
        mod.__file__ = str(script)
        exec(compile(script.read_text(), str(script), 'exec'), mod.__dict__)
        orig_atomic = mod.atomic_write

        def fail_main_write(path, data, mode=None):
            if Path(path).resolve() == main_lua.resolve():
                raise OSError('injected main hyprland.lua write failure')
            return orig_atomic(path, data, mode)

        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, 'argv', [str(script), '--force']), \
             patch.object(mod, 'atomic_write', side_effect=fail_main_write):
            rc = mod.main()
        assert rc == 1
        assert sentinel_rollback.read_text() == 'must survive rollback\n'
        assert not list(hypr_dir.glob('.edit_here.*'))
        print('PASS overlay: full --force rolls back edit_here cleanly on publication failure')


def stat_mode(path):
    return path.stat().st_mode & 0o777


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--script', type=Path, default=ROOT / 'terminal_clipboard.sh')
    parser.add_argument('--benchmark', type=Path, nargs='+')
    parser.add_argument('--runs', type=int, default=30)
    parser.add_argument('--persistence-only', action='store_true')
    parser.add_argument('--integration-only', action='store_true')
    parser.add_argument('--frontend-only', action='store_true')
    parser.add_argument('--overlay-only', action='store_true')
    parser.add_argument('--ecosystem-stress', action='store_true')
    args = parser.parse_args()
    if args.ecosystem_stress:
        persistence(combined=True)
        sys.exit(0)
    if args.overlay_only:
        overlay()
        sys.exit(0)
    if args.frontend_only:
        frontend()
        sys.exit(0)
    if args.integration_only:
        integration()
        sys.exit(0)
    if args.persistence_only:
        persistence()
        sys.exit(0)
    if args.benchmark:
        benchmark([p.resolve() for p in args.benchmark], args.runs)
    else:
        print(f'{suite(args.script)} groups passed')

    if len(sys.argv) == 1:
        stress()
        daemon()
        persistence()
        integration()
        frontend()
        overlay()
CLIP_VERIFY_PYTHON
