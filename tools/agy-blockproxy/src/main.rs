//! Loopback HTTPS (CONNECT-only) proxy for `scripts/agy`.
//!
//! agy runs against the CLIProxyAPI relay with the relay token as its OAuth
//! bearer. Env vars point its Cloud Code / AICode / userinfo clients at the
//! relay, but some code paths still dial Google directly, which would hand the
//! relay token to Google. On Linux the relay's Nix module maps those hosts to
//! loopback in a private mount namespace; macOS has no per-process hosts file,
//! so the wrapper sets HTTPS_PROXY to this proxy instead. It refuses CONNECT to
//! the hosts below and tunnels everything else, so agy's tools and the
//! commands it spawns keep their network access.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::thread;
use std::time::Duration;

const DEFAULT_LISTEN: &str = "127.0.0.1:8318";

/// Mirrors the host list in the relay's agy-module.nix.
const BLOCKED_HOSTS: &[&str] = &[
    "play.googleapis.com",
    "aicode.googleapis.com",
    "agentaicode.googleapis.com",
    "businessaicode.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "autopush-aicode.sandbox.googleapis.com",
    "autopush-cloudcode-pa.sandbox.googleapis.com",
    "jetski-webchannel.googleapis.com",
    "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
];

/// Caps the request head so a misbehaving client cannot grow it unbounded.
const MAX_HEAD_BYTES: u64 = 16 * 1024;

fn is_blocked(host: &str) -> bool {
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    BLOCKED_HOSTS.contains(&host.as_str())
}

/// Parses `CONNECT host:port HTTP/1.1` into host and port (IPv6 in brackets).
fn parse_connect(request_line: &str) -> Option<(String, u16)> {
    let mut parts = request_line.split_ascii_whitespace();
    if parts.next()? != "CONNECT" {
        return None;
    }
    let (host, port) = parts.next()?.rsplit_once(':')?;
    let host = host
        .strip_prefix('[')
        .and_then(|h| h.strip_suffix(']'))
        .unwrap_or(host);
    Some((host.to_string(), port.parse().ok()?))
}

fn respond(client: &mut TcpStream, status: &str) -> io::Result<()> {
    write!(
        client,
        "HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
    )
}

fn pipe(mut from: TcpStream, mut to: TcpStream) {
    let _ = io::copy(&mut from, &mut to);
    let _ = to.shutdown(Shutdown::Write);
}

fn handle(mut client: TcpStream) -> io::Result<()> {
    client.set_read_timeout(Some(Duration::from_secs(30)))?;
    let mut head = BufReader::new(client.try_clone()?.take(MAX_HEAD_BYTES));
    let mut request_line = String::new();
    head.read_line(&mut request_line)?;
    loop {
        let mut header = String::new();
        if head.read_line(&mut header)? == 0 || header.trim_end().is_empty() {
            break;
        }
    }

    let Some((host, port)) = parse_connect(&request_line) else {
        return respond(&mut client, "405 Method Not Allowed");
    };
    if is_blocked(&host) {
        eprintln!("agy-blockproxy: blocked {host}:{port}");
        return respond(&mut client, "403 Forbidden");
    }
    let mut upstream = match TcpStream::connect((host.as_str(), port)) {
        Ok(stream) => stream,
        Err(err) => {
            eprintln!("agy-blockproxy: {host}:{port}: {err}");
            return respond(&mut client, "502 Bad Gateway");
        }
    };

    client.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")?;
    client.set_read_timeout(None)?;
    // Bytes the client sent right after the head (e.g. an eager TLS hello).
    upstream.write_all(head.buffer())?;

    let to_upstream = (client.try_clone()?, upstream.try_clone()?);
    let forward = thread::spawn(move || pipe(to_upstream.0, to_upstream.1));
    pipe(upstream, client);
    let _ = forward.join();
    Ok(())
}

fn serve(listener: TcpListener) {
    for client in listener.incoming().flatten() {
        thread::spawn(move || {
            if let Err(err) = handle(client) {
                eprintln!("agy-blockproxy: {err}");
            }
        });
    }
}

fn main() {
    let listen = std::env::args()
        .nth(1)
        .unwrap_or_else(|| DEFAULT_LISTEN.to_string());
    let listener = TcpListener::bind(&listen).unwrap_or_else(|err| {
        eprintln!("agy-blockproxy: cannot listen on {listen}: {err}");
        std::process::exit(1);
    });
    serve(listener);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn start_proxy() -> u16 {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        thread::spawn(move || serve(listener));
        port
    }

    fn send(proxy: u16, request: &str) -> (TcpStream, String) {
        let mut stream = TcpStream::connect(("127.0.0.1", proxy)).unwrap();
        stream.write_all(request.as_bytes()).unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut status = String::new();
        reader.read_line(&mut status).unwrap();
        (stream, status)
    }

    #[test]
    fn parses_connect_targets() {
        assert_eq!(
            parse_connect("CONNECT example.com:443 HTTP/1.1\r\n"),
            Some(("example.com".into(), 443))
        );
        assert_eq!(
            parse_connect("CONNECT [::1]:8443 HTTP/1.1\r\n"),
            Some(("::1".into(), 8443))
        );
        assert_eq!(parse_connect("GET http://example.com/ HTTP/1.1\r\n"), None);
        assert_eq!(parse_connect("CONNECT example.com HTTP/1.1\r\n"), None);
    }

    #[test]
    fn blocks_listed_hosts_case_and_dot_insensitively() {
        assert!(is_blocked("play.googleapis.com"));
        assert!(is_blocked("Play.GoogleAPIs.com."));
        assert!(!is_blocked("googleapis.com"));
        assert!(!is_blocked("www.googleapis.com"));
    }

    #[test]
    fn refuses_blocked_host() {
        let proxy = start_proxy();
        let (_, status) = send(
            proxy,
            "CONNECT cloudcode-pa.googleapis.com:443 HTTP/1.1\r\nHost: x\r\n\r\n",
        );
        assert!(status.starts_with("HTTP/1.1 403"), "{status}");
    }

    #[test]
    fn refuses_plain_http() {
        let proxy = start_proxy();
        let (_, status) = send(proxy, "GET http://example.com/ HTTP/1.1\r\n\r\n");
        assert!(status.starts_with("HTTP/1.1 405"), "{status}");
    }

    #[test]
    fn tunnels_other_hosts_both_ways() {
        let echo = TcpListener::bind("127.0.0.1:0").unwrap();
        let echo_port = echo.local_addr().unwrap().port();
        thread::spawn(move || {
            let (mut conn, _) = echo.accept().unwrap();
            let mut buf = [0u8; 5];
            conn.read_exact(&mut buf).unwrap();
            conn.write_all(&buf).unwrap();
        });

        let proxy = start_proxy();
        let mut stream = TcpStream::connect(("127.0.0.1", proxy)).unwrap();
        // "hello" rides in the same write as the head, like an eager TLS hello.
        write!(
            stream,
            "CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n\r\nhello"
        )
        .unwrap();
        let mut reader = BufReader::new(stream);
        let mut status = String::new();
        reader.read_line(&mut status).unwrap();
        assert!(status.starts_with("HTTP/1.1 200"), "{status}");
        let mut blank = String::new();
        reader.read_line(&mut blank).unwrap();
        let mut echoed = [0u8; 5];
        reader.read_exact(&mut echoed).unwrap();
        assert_eq!(&echoed, b"hello");
    }
}
