"""Build Nekodrop's pinned WirDrop account client with Linux platform adapters."""
import hashlib
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import urllib.request

PIN = '7c5308ca7fb9ee3d375e4c4ca93f7f9d6a7542a6'
SHA = 'f5e1f4cde9d286a72ab2b8709a3ff62a65f26afbdf1915aefeef229f6eb0c7c7'
HERE = Path(__file__).resolve().parent
CACHE = HERE.parent / '.zig-cache' / 'wirdrop' / PIN


def put(path, data):
    if not path.is_file() or path.read_bytes() != data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def prepare():
    archive = CACHE / 'source.tar.gz'
    if not archive.exists():
        with urllib.request.urlopen(f'https://codeload.github.com/JungyoKim/WirDrop/tar.gz/{PIN}', timeout=60) as r:
            put(archive, r.read(64 << 20))
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA:
        archive.unlink()
        raise ValueError('Unexpected WirDrop source checksum')
    with tarfile.open(fileobj=io.BytesIO(data)) as source:
        def get(name):
            entry = source.extractfile(f'WirDrop-{PIN}/{name}')
            if entry is None:
                raise ValueError(f'Missing WirDrop input {name}')
            return entry.read()
        put(CACHE / 'LICENSE', get('LICENSE'))
        put(CACHE / 'Cargo.toml', get('crates/appleid/Cargo.toml'))
        if not (CACHE / 'Cargo.lock').exists():
            put(CACHE / 'Cargo.lock', get('Cargo.lock'))
        put(CACHE / 'src/apple_root_ca.der', get('vendor/owly-airdrop/src/proto/apple_root_ca.der'))
        for module in ('aidc', 'contacts', 'http', 'gsa', 'name', 'main', 'srp'):
            code = get(f'crates/appleid/src/{module}.rs').decode()
            if module == 'aidc':
                start = code.index('    use std::os::windows::process::CommandExt;')
                end = code.index('    let hashes = record_hashes(record)?;', start)
                code = code[:start] + '''    use std::os::unix::fs::DirBuilderExt;
    std::fs::DirBuilder::new().mode(0o700).recursive(true).create(dir).map_err(|e| e.to_string())?;
''' + code[end:]
            if module == 'gsa':
                code = code[:code.index('fn log_status(')] + code[code.index('fn code_headers('):]
                code = code.replace('    log_status(&status);', '')
                # GrandSlam can reject an unnamed client at init (-20970), before
                # checking a password. Scope the app identity to GsService2.
                anchor = '        .post(SERVICE)\n'
                pos = code.index(anchor) + len(anchor)
                code = code[:pos] + '''        .header("X-Apple-Client-App-Name", "Nanodrop")
        .header("X-Apple-I-Client-Bundle-Id", "dev.nanoui.nanodrop")
''' + code[pos:]
                # NekoDrop #421: Apple's current SMS endpoint rejects the trailing slash.
                code = code.replace('{AUTH}/verify/phone/"', '{AUTH}/verify/phone"')
                code = code.replace('''            let phone = text_code(&session, anisette).await?;
            verify_text_code(&session, anisette, phone, &code(true)).await?;''', '''            match text_code(&session, anisette).await {
                Ok(phone) => verify_text_code(&session, anisette, phone, &code(true)).await?,
                Err(_) => {
                    let sent = push_code(&session, anisette).await;
                    validate_code(&session, anisette, &code(sent)).await?;
                }
            }''')
            if module == 'contacts':
                anchor = '    let m = reqwest::Method::from_bytes('
                code = code.replace(anchor, '''    let endpoint = reqwest::Url::parse(url).map_err(|_| "invalid CardDAV address")?;
    if endpoint.port_or_known_default() != Some(443) || !endpoint.host_str().is_some_and(|h|
        h.ends_with(".icloud.com") || h.ends_with(".icloud.com.cn")) {
        return Err("unexpected CardDAV host".into());
    }
''' + anchor)
            if module == 'http':
                code = code.replace('../../../vendor/owly-airdrop/src/proto/', '')
                code = code.replace('reqwest::Client::builder()',
                                    'reqwest::Client::builder().https_only(true).redirect(reqwest::redirect::Policy::none())')
            if module == 'main':
                # Keep all stdout machine-readable on renewal, too. No account log on disk.
                code = code[:code.index('pub fn log_line')] + code[code.index('fn event('):]
                code = '\n'.join(line for line in code.splitlines() if 'log_line(' not in line) + '\n'
                code = code.replace('static JSON: AtomicBool = AtomicBool::new(false)',
                                    'static JSON: AtomicBool = AtomicBool::new(true)')
            put(CACHE / f'src/{module}.rs', code.encode())
        for module in ('anisette', 'secret'):
            put(CACHE / f'src/{module}.rs', (HERE / f'{module}.rs').read_bytes())


if __name__ == '__main__':
    prepare()
    # Cargo prunes unrelated Windows workspace members from the upstream lock.
    if sys.argv[1:] == ['--fetch']:
        host = next(line[6:] for line in subprocess.check_output(['rustc', '-vV'], text=True).splitlines()
                    if line.startswith('host: '))
        subprocess.run(['cargo', 'fetch', '--target', host], cwd=CACHE, check=True)
        sys.exit(0)
    subprocess.run(['cargo', 'build', '--release', '--quiet'], cwd=CACHE, check=True)
    shutil.copy2(CACHE / 'target/release/appleid', sys.argv[1])
    shutil.copy2(CACHE / 'LICENSE', sys.argv[2])
