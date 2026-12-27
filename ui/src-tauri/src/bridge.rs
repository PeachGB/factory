//! The only connection between the window and the service: NDJSON JSON-RPC over a Unix socket.
//!
//! One task owns the socket. It reconnects with backoff and resumes every subscription from the last cursor it
//! delivered, so the window never has to know that the connection was lost, only that it is.
use std::collections::HashMap;
use std::path::PathBuf;
use std::time::Duration;

use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::net::unix::{OwnedReadHalf, OwnedWriteHalf};
use tokio::sync::{mpsc, oneshot};
use tokio::time::{Instant, sleep, timeout};

const MAX_LINE: u64 = 8 * 1024 * 1024;
const MAX_REQUEST: usize = 1024 * 1024;
const HELLO_TIMEOUT: Duration = Duration::from_secs(5);
const WRITE_TIMEOUT: Duration = Duration::from_secs(30);
const RETRY_MIN: Duration = Duration::from_millis(500);
const RETRY_MAX: Duration = Duration::from_secs(10);

pub type Reply = Result<Value, Value>;
pub type Sink = Box<dyn Fn(Value) -> bool + Send>;

pub enum Command {
    Call { method: String, params: Value, reply: oneshot::Sender<Reply> },
    Subscribe { id: u32, params: Value, sink: Sink, reply: oneshot::Sender<Reply> },
    Unsubscribe { id: u32 },
    /// The service may be up now: do not wait for the rest of the backoff.
    Retry,
}

struct Subscription {
    params: Value,
    sink: Sink,
    cursor: Option<i64>,
    remote: Option<i64>,
}

enum Pending {
    Call(oneshot::Sender<Reply>),
    Subscribe { id: u32, reply: Option<oneshot::Sender<Reply>> },
    Ignore,
}

/// An error in the shape of the API, for what happens on this side of the socket.
pub fn error(kind: &str, message: &str) -> Value {
    json!({"code": -32603, "message": message, "data": {"kind": kind}})
}

pub fn socket_path() -> PathBuf {
    if let Some(path) = std::env::var_os("FACTORY_GRAPH_SOCKET") {
        return path.into();
    }
    let base = std::env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from).unwrap_or_else(|| PathBuf::from("/nonexistent"));
    base.join("factory-graph/api.sock")
}

pub struct Bridge<F> {
    path: PathBuf,
    commands: mpsc::UnboundedReceiver<Command>,
    state: F,
    subscriptions: HashMap<u32, Subscription>,
    pending: HashMap<u64, Pending>,
    next_id: u64,
}

impl<F: Fn(Value) + Send> Bridge<F> {
    /// `state` receives `{"connected": bool, "hello"?: {...}, "error"?: str}` on every change.
    pub fn new(path: PathBuf, commands: mpsc::UnboundedReceiver<Command>, state: F) -> Self {
        Self { path, commands, state, subscriptions: HashMap::new(), pending: HashMap::new(), next_id: 1 }
    }

    pub async fn run(mut self) {
        let mut wait = RETRY_MIN;
        loop {
            match self.connect().await {
                Ok((reader, writer, hello)) => {
                    wait = RETRY_MIN;
                    (self.state)(json!({"connected": true, "hello": hello}));
                    let open = self.serve(reader, writer).await;
                    for (_, entry) in self.pending.drain() {
                        if let Pending::Call(reply) | Pending::Subscribe { reply: Some(reply), .. } = entry {
                            let _ = reply.send(Err(error("DISCONNECTED", "the service closed the connection")));
                        }
                    }
                    for sub in self.subscriptions.values_mut() {
                        sub.remote = None;
                    }
                    if !open {
                        return;
                    }
                    (self.state)(json!({"connected": false}));
                }
                Err(message) => (self.state)(json!({"connected": false, "error": message})),
            }
            if !self.idle(wait).await {
                return;
            }
            wait = (wait * 2).min(RETRY_MAX);
        }
    }

    async fn connect(&mut self) -> Result<(BufReader<OwnedReadHalf>, OwnedWriteHalf, Value), String> {
        let stream = UnixStream::connect(&self.path).await.map_err(|e| e.to_string())?;
        let (read, mut write) = stream.into_split();
        let mut reader = BufReader::new(read);
        let hello = json!({"jsonrpc": "2.0", "id": 0, "method": "system.hello",
            "params": {"client": "factory-graph-app", "version": env!("CARGO_PKG_VERSION"), "notify": true}});
        send(&mut write, &hello).await?;
        let line = timeout(HELLO_TIMEOUT, read_line(&mut reader)).await.map_err(|_| "the service did not answer")??;
        let answer = line.ok_or("the service closed the connection")?;
        match answer.get("result") {
            Some(result) => Ok((reader, write, result.clone())),
            None => Err(format!("the service refused the connection: {}", answer["error"]["message"])),
        }
    }

    /// Answers commands with an error until `wait` is over. False when the application is closing.
    async fn idle(&mut self, wait: Duration) -> bool {
        let deadline = Instant::now() + wait;
        loop {
            tokio::select! {
                _ = tokio::time::sleep_until(deadline) => return true,
                command = self.commands.recv() => match command {
                    None => return false,
                    Some(Command::Retry) => return true,
                    Some(Command::Call { reply, .. }) => {
                        let _ = reply.send(Err(error("DISCONNECTED", "the service is not running")));
                    }
                    Some(Command::Subscribe { reply, .. }) => {
                        let _ = reply.send(Err(error("DISCONNECTED", "the service is not running")));
                    }
                    Some(Command::Unsubscribe { id }) => { self.subscriptions.remove(&id); }
                },
            }
        }
    }

    /// Runs until the connection drops (true) or the application closes (false).
    async fn serve(&mut self, reader: BufReader<OwnedReadHalf>, mut writer: OwnedWriteHalf) -> bool {
        // The reader has its own task: a half-read line must survive the other branch of the select.
        let (lines, mut incoming) = mpsc::channel::<Value>(16);
        let task = tauri::async_runtime::spawn(async move {
            let mut reader = reader;
            while let Ok(Some(message)) = read_line(&mut reader).await {
                if lines.send(message).await.is_err() {
                    break;
                }
            }
        });
        let known: Vec<u32> = self.subscriptions.keys().copied().collect();
        let mut alive = true;
        for id in known {
            alive = alive && self.request_subscription(&mut writer, id, None).await;
        }
        let open = loop {
            if !alive {
                break true;
            }
            tokio::select! {
                message = incoming.recv() => match message {
                    None => break true,
                    Some(message) => alive = self.receive(&mut writer, message).await,
                },
                command = self.commands.recv() => match command {
                    None => break false,
                    Some(command) => alive = self.execute(&mut writer, command).await,
                },
            }
        };
        task.abort();
        open
    }

    async fn request(&mut self, writer: &mut OwnedWriteHalf, method: &str, params: Value, pending: Pending) -> bool {
        let id = self.next_id;
        self.next_id += 1;
        self.pending.insert(id, pending);
        let message = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        send(writer, &message).await.is_ok()
    }

    async fn request_subscription(
        &mut self, writer: &mut OwnedWriteHalf, id: u32, reply: Option<oneshot::Sender<Reply>>,
    ) -> bool {
        let Some(sub) = self.subscriptions.get(&id) else { return true };
        let mut params = sub.params.clone();
        if let Some(cursor) = sub.cursor {
            params["cursor"] = json!(cursor);
        }
        self.request(writer, "event.subscribe", params, Pending::Subscribe { id, reply }).await
    }

    async fn execute(&mut self, writer: &mut OwnedWriteHalf, command: Command) -> bool {
        match command {
            Command::Retry => true,
            Command::Call { method, params, reply } => {
                if serde_json::to_string(&params).map_or(0, |text| text.len()) > MAX_REQUEST - 4096 {
                    let _ = reply.send(Err(error("TOO_LARGE", "the request is larger than 1 MiB")));
                    return true;
                }
                self.request(writer, &method, params, Pending::Call(reply)).await
            }
            Command::Subscribe { id, params, sink, reply } => {
                let cursor = params.get("cursor").and_then(Value::as_i64);
                self.subscriptions.insert(id, Subscription { params, sink, cursor, remote: None });
                self.request_subscription(writer, id, Some(reply)).await
            }
            Command::Unsubscribe { id } => {
                match self.subscriptions.remove(&id).and_then(|sub| sub.remote) {
                    Some(remote) => self.stop_remote(writer, remote).await,
                    None => true,
                }
            }
        }
    }

    async fn stop_remote(&mut self, writer: &mut OwnedWriteHalf, remote: i64) -> bool {
        self.request(writer, "event.unsubscribe", json!({"subscription": remote}), Pending::Ignore).await
    }

    async fn receive(&mut self, writer: &mut OwnedWriteHalf, mut message: Value) -> bool {
        if message["method"] == "event.batch" {
            let params = message["params"].take();
            let remote = params["subscription"].as_i64();
            let cursor = params["cursor"].as_i64();
            let found = self.subscriptions.iter_mut().find(|(_, sub)| sub.remote.is_some() && sub.remote == remote);
            if let Some((&id, sub)) = found {
                sub.cursor = cursor.or(sub.cursor);
                if !(sub.sink)(params) {
                    self.subscriptions.remove(&id);
                    if let Some(remote) = remote {
                        return self.stop_remote(writer, remote).await;
                    }
                }
            }
            return true;
        }
        let Some(entry) = message["id"].as_u64().and_then(|id| self.pending.remove(&id)) else { return true };
        let failed = message.get("error").is_some();
        let outcome: Reply = if failed { Err(message["error"].take()) } else { Ok(message["result"].take()) };
        match entry {
            Pending::Ignore => {}
            Pending::Call(reply) => {
                let _ = reply.send(outcome);
            }
            Pending::Subscribe { id, reply } => {
                if let Ok(result) = &outcome {
                    let remote = result["subscription"].as_i64();
                    match self.subscriptions.get_mut(&id) {
                        Some(sub) => {
                            sub.remote = remote;
                            sub.cursor = sub.cursor.or(result["cursor"].as_i64());
                        }
                        // The window left while the request was on its way.
                        None => if let Some(remote) = remote { return self.stop_remote(writer, remote).await },
                    }
                } else {
                    self.subscriptions.remove(&id);
                }
                if let Some(reply) = reply {
                    let _ = reply.send(outcome);
                }
            }
        }
        true
    }
}

async fn send(writer: &mut OwnedWriteHalf, message: &Value) -> Result<(), String> {
    let mut line = message.to_string();
    line.push('\n');
    match timeout(WRITE_TIMEOUT, writer.write_all(line.as_bytes())).await {
        Ok(result) => result.map_err(|e| e.to_string()),
        Err(_) => Err("the service is not reading".into()),
    }
}

async fn read_line(reader: &mut BufReader<OwnedReadHalf>) -> Result<Option<Value>, String> {
    let mut line = Vec::new();
    let count = (&mut *reader).take(MAX_LINE + 1).read_until(b'\n', &mut line).await.map_err(|e| e.to_string())?;
    if count == 0 {
        return Ok(None);
    }
    if line.last() != Some(&b'\n') {
        return Err("the service sent an incomplete or oversize line".into());
    }
    serde_json::from_slice(&line).map(Some).map_err(|e| e.to_string())
}

/// Lets a freshly started service bind its socket before the first retry.
pub async fn settle() {
    sleep(Duration::from_millis(400)).await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};
    use tokio::net::UnixListener;

    struct Peer { reader: BufReader<OwnedReadHalf>, writer: OwnedWriteHalf }

    impl Peer {
        async fn accept(listener: &UnixListener) -> Self {
            let (stream, _) = listener.accept().await.unwrap();
            let (read, writer) = stream.into_split();
            let mut peer = Self { reader: BufReader::new(read), writer };
            let hello = peer.next().await;
            assert_eq!(hello["method"], "system.hello");
            peer.answer(&hello, json!({"api": 1, "cursor": 10})).await;
            peer
        }
        async fn next(&mut self) -> Value {
            timeout(Duration::from_secs(5), read_line(&mut self.reader)).await.unwrap().unwrap().unwrap()
        }
        async fn answer(&mut self, request: &Value, result: Value) {
            send(&mut self.writer, &json!({"jsonrpc": "2.0", "id": request["id"], "result": result})).await.unwrap();
        }
        async fn batch(&mut self, subscription: i64, seq: i64) {
            let params = json!({"subscription": subscription, "events": [{"seq": seq}], "cursor": seq});
            send(&mut self.writer, &json!({"jsonrpc": "2.0", "method": "event.batch", "params": params})).await.unwrap();
        }
    }

    fn start(path: PathBuf) -> (mpsc::UnboundedSender<Command>, Arc<Mutex<Vec<Value>>>) {
        let (tx, rx) = mpsc::unbounded_channel();
        let states = Arc::new(Mutex::new(Vec::new()));
        let seen = states.clone();
        tokio::spawn(Bridge::new(path, rx, move |v| seen.lock().unwrap().push(v)).run());
        (tx, states)
    }

    #[tokio::test]
    async fn answers_match_their_requests_out_of_order() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s");
        let listener = UnixListener::bind(&path).unwrap();
        let (tx, _) = start(path);
        let mut peer = Peer::accept(&listener).await;
        let (a, first) = oneshot::channel();
        let (b, second) = oneshot::channel();
        tx.send(Command::Call { method: "x.a".into(), params: json!({}), reply: a }).ok().unwrap();
        tx.send(Command::Call { method: "x.b".into(), params: json!({}), reply: b }).ok().unwrap();
        let (one, two) = (peer.next().await, peer.next().await);
        peer.answer(&two, json!("b")).await;
        peer.answer(&one, json!("a")).await;
        assert_eq!(first.await.unwrap().unwrap(), "a");
        assert_eq!(second.await.unwrap().unwrap(), "b");
    }

    #[tokio::test]
    async fn a_lost_connection_fails_calls_and_resumes_events_from_the_cursor() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s");
        let listener = UnixListener::bind(&path).unwrap();
        let (tx, states) = start(path);
        let mut peer = Peer::accept(&listener).await;
        let (events, mut got) = mpsc::unbounded_channel();
        let (reply, subscribed) = oneshot::channel();
        let sink: Sink = Box::new(move |v| events.send(v["cursor"].as_i64().unwrap()).is_ok());
        tx.send(Command::Subscribe { id: 1, params: json!({"cursor": 10}), sink, reply }).ok().unwrap();
        let request = peer.next().await;
        assert_eq!(request["params"]["cursor"], 10);
        peer.answer(&request, json!({"subscription": 3, "cursor": 10})).await;
        subscribed.await.unwrap().unwrap();
        peer.batch(3, 14).await;
        assert_eq!(got.recv().await, Some(14));

        let (reply, lost) = oneshot::channel();
        tx.send(Command::Call { method: "x.a".into(), params: json!({}), reply }).ok().unwrap();
        peer.next().await;
        drop(peer);
        assert_eq!(lost.await.unwrap().unwrap_err()["data"]["kind"], "DISCONNECTED");

        let mut peer = Peer::accept(&listener).await;
        let request = peer.next().await;
        assert_eq!(request["method"], "event.subscribe");
        assert_eq!(request["params"]["cursor"], 14);
        peer.answer(&request, json!({"subscription": 1, "cursor": 14})).await;
        peer.batch(1, 15).await;
        assert_eq!(got.recv().await, Some(15));
        let seen: Vec<bool> = states.lock().unwrap().iter().map(|s| s["connected"].as_bool().unwrap()).collect();
        assert_eq!(seen, [true, false, true]);
    }

    #[tokio::test]
    async fn without_a_service_calls_fail_at_once() {
        let dir = tempfile::tempdir().unwrap();
        let (tx, _) = start(dir.path().join("missing"));
        let (reply, answer) = oneshot::channel();
        tx.send(Command::Call { method: "x.a".into(), params: json!({}), reply }).ok().unwrap();
        let failed = timeout(Duration::from_secs(1), answer).await.unwrap().unwrap().unwrap_err();
        assert_eq!(failed["data"]["kind"], "DISCONNECTED");
    }
}
