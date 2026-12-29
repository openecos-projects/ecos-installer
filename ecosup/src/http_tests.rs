// Real HTTP/1.1 server. In sandboxes that prohibit bind(2) the same server
// reads the wire protocol on a connected local socket pair instead of TCP.
use super::*;
use contract::{Component, CHUNK};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    os::unix::net::UnixStream,
    sync::{Arc, Mutex},
    thread,
};
use ureq::{
    unversioned::{
        resolver::DefaultResolver,
        transport::{Buffers, ConnectionDetails, Connector, LazyBuffers, NextTimeout, Transport},
    },
    Agent,
};

type Handler = Arc<dyn Fn(&str) -> Vec<u8> + Send + Sync>;
fn serve(mut stream: impl Read + Write, handler: Handler) {
    let mut req = String::new();
    let mut reader = BufReader::new(&mut stream);
    while !req.ends_with("\r\n\r\n") {
        if reader.read_line(&mut req).unwrap() == 0 {
            return;
        }
    }
    let _ = stream.write_all(&handler(&req.to_ascii_lowercase()));
}

#[derive(Clone)]
struct Local(Handler);
impl std::fmt::Debug for Local {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "socketpair")
    }
}
#[derive(Debug)]
struct Socket(std::fs::File, LazyBuffers);
impl Connector for Local {
    type Out = Socket;
    fn connect(&self, _: &ConnectionDetails, _: Option<()>) -> Result<Option<Socket>, ureq::Error> {
        let (a, b) = UnixStream::pair()?;
        let as_file = |s: UnixStream| std::fs::File::from(std::os::fd::OwnedFd::from(s));
        let (a, b) = (as_file(a), as_file(b));
        let h = self.0.clone();
        thread::spawn(move || serve(b, h));
        Ok(Some(Socket(a, LazyBuffers::new(16384, 16384))))
    }
}
impl Transport for Socket {
    fn buffers(&mut self) -> &mut dyn Buffers {
        &mut self.1
    }
    fn transmit_output(&mut self, n: usize, _: NextTimeout) -> Result<(), ureq::Error> {
        self.0.write_all(&self.1.output()[..n])?;
        Ok(())
    }
    fn await_input(&mut self, _: NextTimeout) -> Result<bool, ureq::Error> {
        let n = self.0.read(self.1.input_append_buf())?;
        self.1.input_appended(n);
        Ok(n != 0)
    }
    fn is_open(&mut self) -> bool {
        false
    }
}

struct Server {
    dir: tempfile::TempDir,
    cfg: Config,
    c: Component,
    seen: Arc<Mutex<Vec<String>>>,
    stopped: Arc<std::sync::atomic::AtomicBool>,
}
impl Drop for Server {
    fn drop(&mut self) {
        self.stopped
            .store(true, std::sync::atomic::Ordering::Relaxed);
    }
}
fn server(handler: impl Fn(&str, usize) -> Vec<u8> + Send + Sync + 'static) -> Server {
    let seen = Arc::new(Mutex::new(vec![]));
    let requests = seen.clone();
    let h: Handler = Arc::new(move |req| {
        let n = {
            let mut r = requests.lock().unwrap();
            r.push(req.to_string());
            r.len()
        };
        handler(req, n)
    });
    let dir = tempfile::tempdir().unwrap();
    let args = Cli::parse_from([
        "ecosup",
        "--ecos-home",
        dir.path().to_str().unwrap(),
        "--mirror",
        "cn",
        "--json",
        "fetch",
    ]);
    let mut cfg = Config::new(args.global).unwrap();
    let http = Agent::config_builder()
        .proxy(None)
        .http_status_as_error(false)
        .max_redirects(0)
        .build();
    let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let addr = match TcpListener::bind("127.0.0.1:0") {
        Ok(listener) => {
            let addr = listener.local_addr().unwrap();
            listener.set_nonblocking(true).unwrap();
            let done = stopped.clone();
            thread::spawn(move || {
                while !done.load(std::sync::atomic::Ordering::Relaxed) {
                    if let Ok((s, _)) = listener.accept() {
                        serve(s, h.clone());
                    } else {
                        thread::sleep(std::time::Duration::from_millis(2));
                    }
                }
            });
            cfg.http = http.into();
            addr.to_string()
        }
        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => {
            cfg.http = Agent::with_parts(http, Local(h), DefaultResolver::default());
            "127.0.0.1:8080".into()
        }
        Err(e) => panic!("{e}"),
    };
    let hash = crypto::hash(b"abcdef");
    let c=serde_json::from_value(json!({"archive_name":"ecc.tar","size":6,"chunk_size":CHUNK,"chunk_sha256s":[hash],"archive_sha256":hash,"tree_sha256":hash,"read_only_data":false,
        "mirrors":[{"mirror_id":"cn-cnb","url":format!("http://{addr}/a")},{"mirror_id":"cn-oss","url":format!("http://{addr}/b")}]})).unwrap();
    Server {
        dir,
        cfg,
        c,
        seen,
        stopped,
    }
}
fn response(code: u16, headers: &str, body: &[u8]) -> Vec<u8> {
    let mut v = format!(
        "HTTP/1.1 {code} Test\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n",
        body.len()
    )
    .into_bytes();
    v.extend_from_slice(body);
    v
}
fn ok() -> Vec<u8> {
    response(200, "", b"abcdef")
}
impl Server {
    fn seed(&self, bytes: &[u8]) {
        let path = self
            .cfg
            .cache
            .join(format!("downloads/{}.part", self.c.archive_sha256));
        std::fs::write(&path, bytes).unwrap();
        store::write(&path.with_extension("part.json"),&json!({"archive_sha256":self.c.archive_sha256,"size":self.c.size,"content_encoding":"identity"})).unwrap();
    }
    fn fetch(&self) -> Result<()> {
        downloader::fetch(
            &self.cfg,
            &mirror::Routes::with_cn_cnb_enabled(),
            "ecc",
            &self.c,
        )?;
        assert!(store::valid_archive(
            &store::archive(&self.cfg, &self.c),
            &self.c
        )?);
        Ok(())
    }
    fn requests(&self) -> Vec<String> {
        self.seen.lock().unwrap().clone()
    }
}
#[test]
fn range_206_resumes_after_disconnect() {
    let s = server(|_, n| {
        if n == 1 {
            b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\nabc".to_vec()
        } else {
            response(206, "Content-Range: bytes 3-5/6\r\n", b"def")
        }
    });
    s.fetch().unwrap();
    assert!(s.requests()[1].contains("range: bytes=3-"));
}
#[test]
fn ignores_range_200_truncates() {
    let s = server(|_, _| ok());
    s.seed(b"bad");
    s.fetch().unwrap();
    assert!(s.requests()[0].contains("range: bytes=3-"));
    assert_eq!(s.requests().len(), 1);
}
#[test]
fn range_416_incomplete_restarts_and_complete_verifies() {
    for (prefix, count) in [(&b"abc"[..], 2), (&b"abcdef"[..], 1)] {
        let s = server(|_, n| {
            if n == 1 {
                response(416, "Content-Range: bytes */6\r\n", b"")
            } else {
                ok()
            }
        });
        s.seed(prefix);
        s.fetch().unwrap();
        assert_eq!(s.requests().len(), count);
        if count == 2 {
            assert!(!s.requests()[1].contains("range:"));
        }
    }
}
#[test]
fn invalid_range_or_encoding_switches_to_exact_byte_mirror() {
    for header in [
        "Content-Range: bytes 3-5/9\r\n",
        "Content-Range: bytes 3-5/6\r\nContent-Encoding: gzip\r\n",
    ] {
        let s = server(move |_, n| {
            response(
                206,
                if n == 1 {
                    header
                } else {
                    "Content-Range: bytes 3-5/6\r\n"
                },
                b"def",
            )
        });
        s.seed(b"abc");
        s.fetch().unwrap();
        assert!(s.requests()[1].starts_with("get /b "));
        assert!(s.requests()[1].contains("range: bytes=3-"));
    }
}
#[test]
fn throttle_permission_missing_and_503_backoff_switch_and_stick() {
    for code in [429, 403, 404, 503] {
        let s = server(move |req, _| {
            if req.starts_with("get /a ") {
                response(code, "Retry-After: 90\r\n", b"")
            } else {
                ok()
            }
        });
        s.fetch().unwrap();
        let history: Value = store::read(&s.cfg.state.join("mirrors-health.json")).unwrap();
        if code == 429 {
            assert!(
                history["cn-cnb"]["retry_at"].as_i64().unwrap()
                    > chrono::Utc::now().timestamp_millis() + 80000
            );
        }
        assert_eq!(s.requests().len(), if code == 503 { 4 } else { 2 });
        assert_eq!(
            mirror::Routes::with_cn_cnb_enabled()
                .sources(&s.cfg, &s.c)
                .unwrap()[0]
                .mirror_id,
            "cn-oss"
        );
    }
}
#[test]
fn html_and_bad_hash_quarantined_never_published() {
    for header in ["Content-Type: text/html\r\n", ""] {
        let s = server(move |_, n| {
            if n == 1 {
                response(200, header, b"<html>")
            } else {
                ok()
            }
        });
        s.fetch().unwrap();
        assert_eq!(s.requests().len(), 2);
        assert!(s
            .cfg
            .cache
            .join(format!("downloads/{}.bad", s.c.archive_sha256))
            .exists());
    }
    let mut s = server(|_, _| response(200, "", b"forged"));
    s.c.chunk_sha256s.clear();
    assert!(format!("{:#}", s.fetch().unwrap_err()).contains("SHA_MISMATCH"));
    assert!(!store::archive(&s.cfg, &s.c).exists());
    assert!(!s.dir.path().join("state/active/cli.json").exists());
}
#[test]
fn cn_redirect_and_offline_never_request_github() {
    let mut s = server(|_, _| response(302, "Location: https://github.com/repo\r\n", b""));
    assert!(mirror::get(&s.cfg, &s.c.mirrors[0].url, 0).is_err());
    assert!(mirror::get(&s.cfg, "https://api.github.com/y", 0).is_err());
    s.cfg.opt.offline = true;
    assert!(s.fetch().is_err());
    assert_eq!(s.requests().len(), 1);
}
#[test]
fn simultaneous_installers_share_one_archive() {
    let s = server(|_, _| ok());
    thread::scope(|scope| {
        let a = scope.spawn(|| s.fetch().unwrap());
        s.fetch().unwrap();
        a.join().unwrap();
    });
    assert_eq!(s.requests().len(), 1);
}
#[test]
fn corrupted_second_chunk_resumes_from_verified_8_mib_boundary() {
    let mut s = server(|_, _| {
        response(
            206,
            "Content-Range: bytes 8388608-8388610/8388611\r\n",
            b"end",
        )
    });
    let mut bytes = vec![7; CHUNK as usize];
    s.c.chunk_sha256s = vec![crypto::hash(&bytes), crypto::hash(b"end")];
    bytes.extend_from_slice(b"end");
    s.c.archive_sha256 = crypto::hash(&bytes);
    s.c.size = bytes.len() as u64;
    bytes[CHUNK as usize] = 0;
    s.seed(&bytes);
    s.fetch().unwrap();
    assert!(s.requests()[0].contains("range: bytes=8388608-"));
}

#[test]
fn signed_control_plane_to_verified_archive_and_offline_reuse() {
    use base64::{engine::general_purpose::STANDARD, Engine};
    use ed25519_dalek::{Signer, SigningKey};
    let site = Arc::new(Mutex::new(
        std::collections::HashMap::<String, Vec<u8>>::new(),
    ));
    let files = site.clone();
    let mut s = server(move |req, _| {
        let path = req.split_whitespace().nth(1).unwrap();
        let files = files.lock().unwrap();
        match files.get(path) {
            Some(body) => response(200, "", body),
            None => response(404, "", b""),
        }
    });
    let base = s.c.mirrors[0].url.strip_suffix("/a").unwrap().to_string();
    s.cfg.opt.mirror = base.clone();
    let mut root = json!({"keys":{}});
    let mut sign = |role: &str, kind: &str, payload: Value| {
        let signing = SigningKey::from_bytes(&[if role == "mirrors" { 2 } else { 1 }; 32]);
        root["keys"][role] =
            json!({"role":role,"public_key":STANDARD.encode(signing.verifying_key().as_bytes())});
        let sig = signing.sign(&crypto::canonical(&payload).unwrap());
        serde_json::to_vec(&json!({"kind":kind,"schema_version":1,"payload":payload,"signatures":[{"key_id":role,"role":role,"alg":"ed25519","sig":STANDARD.encode(sig.to_bytes())}]})).unwrap()
    };
    let snapshot = json!({"channel":"nightly","release_tag":"v1-nightly.20261215","schema_version":1,"platform":"linux-x86_64","compatibility":{"pdk_schema":"ics55-v2"},"suites":{"ecc_only":["ecc"]},"components":{"ecc":s.c}});
    let digest = crypto::hash(crypto::canonical(&snapshot).unwrap());
    let snap_path = format!("v1/snapshots/{digest}.json");
    let channel = json!({"channel":"nightly","version":1,"min_ecosup_version":"0.1.0","expires_at":"2099-01-01T00:00:00Z","latest":{"tag":snapshot["release_tag"],"snapshot_digest":digest,"snapshot_path":snap_path}});
    let routes = json!({"version":1,"expires_at":"2099-01-01T00:00:00Z","regions":{"cn":{"data_plane":["new-source"]}},"mirrors":{"new-source":{"region":"cn","enabled":true,"base_url":base,"object_path":"custom/{sha256}/{name}"}}});
    let history = s.cfg.state.join("mirrors-health.json");
    mirror::Routes::load(&s.cfg).unwrap();
    assert!(store::read::<Value>(&history).unwrap()["custom"]["retry_at"].is_i64());
    s.seen.lock().unwrap().clear();
    let mut files = site.lock().unwrap();
    files.insert(
        "/v1/mirrors.json".into(),
        sign("mirrors", "mirrors", routes),
    );
    files.insert(
        "/v1/channels/nightly.json".into(),
        sign("nightly", "channel", channel),
    );
    files.insert(
        format!("/{snap_path}"),
        sign("nightly", "snapshot", snapshot),
    );
    files.insert(
        format!("/v1/objects/sha256/{}/ecc.tar", s.c.archive_sha256),
        b"abcdef".to_vec(),
    );
    drop(files);
    let trust = s.dir.path().join("trust.json");
    store::write(&trust, &root).unwrap();
    s.cfg.opt.trust_root = Some(trust);
    let request = || Cli::parse_from(["ecosup", "fetch", "--nightly", "--ecc-only"]).command;
    run(&s.cfg, request()).unwrap();
    assert_eq!(s.requests().len(), 4);
    s.cfg.opt.offline = true;
    run(&s.cfg, request()).unwrap();
    assert_eq!(s.requests().len(), 4);
    s.cfg.opt.offline = false;
    let routes = mirror::Routes::load(&s.cfg).unwrap();
    assert!(store::read::<Value>(&history).unwrap()["custom"]["last_success"].is_i64());
    s.cfg.opt.mirror = "cn".into();
    let sources = routes.sources(&s.cfg, &s.c).unwrap();
    assert_eq!(sources.len(), 1);
    assert_eq!(
        sources[0].url,
        format!("{base}/custom/{}/ecc.tar", s.c.archive_sha256)
    );
}

#[test]
fn different_mirror_identity_never_appends_to_primary_bytes() {
    let mut s = server(|_, _| response(200, "", b"mirror!"));
    let src = &mut s.c.mirrors[0];
    src.sha256 = Some(crypto::hash(b"mirror!"));
    src.size = Some(7);
    src.strip_prefix = Some("alternate".into());
    s.seed(b"abc");
    let (v, _) =
        downloader::fetch(&s.cfg, &mirror::Routes::with_cn_cnb_enabled(), "ecc", &s.c).unwrap();
    assert!(!s.requests()[0].contains("range:"));
    assert_eq!(v.strip_prefix, "alternate");
    assert!(store::valid_archive(&store::archive(&s.cfg, &v), &v).unwrap());
    assert!(!store::archive(&s.cfg, &s.c).exists());
}

#[test]
fn bundled_release_object_paths() {
    let mut s = server(|_, _| unreachable!());
    s.c.mirrors.clear();
    for (region, base) in [
        (
            "cn",
            "https://cnb.cool/ecoslab/ecos-installer/-/releases/download",
        ),
        (
            "global",
            "https://github.com/openecos-projects/ecos-installer/releases/download",
        ),
    ] {
        s.cfg.opt.mirror = region.into();
        let sources = mirror::Routes::with_cn_cnb_enabled()
            .sources(&s.cfg, &s.c)
            .unwrap();
        assert_eq!(
            sources[0].url,
            format!("{base}/sha256-{}/ecc.tar", s.c.archive_sha256)
        );
    }
}
