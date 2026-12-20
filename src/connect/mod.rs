//! Host-specific DeskDive MCP registration.
use serde_json::{Value, json};
use std::{
    fs, io,
    io::Write,
    path::{Path, PathBuf},
};
use toml_edit::{DocumentMut, Item, Table};

#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum)]
pub enum HostKind {
    #[value(alias = "claude")]
    ClaudeCode,
    Codex,
    #[value(name = "opencode", alias = "open-code")]
    OpenCode,
    Cursor,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ConnectOutcome {
    WouldAdd,
    WouldRemove,
    Added,
    AlreadyConnected,
    Removed,
    AlreadyDisconnected,
}

impl HostKind {
    pub fn default_path(self) -> io::Result<PathBuf> {
        if self == Self::Codex
            && let Some(home) = std::env::var_os("CODEX_HOME").filter(|p| !p.is_empty())
        {
            return Ok(PathBuf::from(home).join("config.toml"));
        }
        Ok(std::env::home_dir()
            .ok_or_else(|| io::Error::other("home directory unavailable"))?
            .join(match self {
                Self::ClaudeCode => ".claude.json",
                Self::Codex => ".codex/config.toml",
                Self::OpenCode => ".config/opencode/opencode.json",
                Self::Cursor => ".cursor/mcp.json",
            }))
    }
}
pub fn connect(
    host: HostKind,
    binary_path: &Path,
    config_path_override: Option<&Path>,
) -> io::Result<ConnectOutcome> {
    update(host, Some(binary_path), config_path_override, false)
}
pub fn disconnect(
    host: HostKind,
    config_path_override: Option<&Path>,
) -> io::Result<ConnectOutcome> {
    update(host, None, config_path_override, false)
}
pub(crate) fn update(
    host: HostKind,
    binary: Option<&Path>,
    path: Option<&Path>,
    dry_run: bool,
) -> io::Result<ConnectOutcome> {
    let binary = binary
        .map(|p| p.to_str().ok_or(io::ErrorKind::InvalidInput))
        .transpose()?;
    let path = match path {
        Some(p) => p.to_owned(),
        None => host.default_path()?,
    };
    // Atomic rename would silently replace a user's dotfiles symlink.
    match path.symlink_metadata() {
        Ok(meta) if !meta.is_file() => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Use --host-config with a regular file",
            ));
        }
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
        _ => {}
    }
    let original = match fs::read_to_string(&path) {
        Ok(s) => Some(s),
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => return Err(e),
    };
    let next = match host {
        HostKind::Codex => edit_toml(original.as_deref().unwrap_or(""), binary)?,
        HostKind::OpenCode => edit_opencode_json(original.as_deref().unwrap_or("{}"), binary)?,
        HostKind::ClaudeCode | HostKind::Cursor => {
            edit_json(original.as_deref().unwrap_or("{}"), "mcpServers", binary)?
        }
    };
    let Some(next) = next else {
        return Ok(if binary.is_some() {
            ConnectOutcome::AlreadyConnected
        } else {
            ConnectOutcome::AlreadyDisconnected
        });
    };
    if dry_run {
        return Ok(if binary.is_some() {
            ConnectOutcome::WouldAdd
        } else {
            ConnectOutcome::WouldRemove
        });
    }
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension(uuid::Uuid::new_v4().to_string());
    let mut opts = fs::OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut f = opts.write(true).create_new(true).open(&tmp)?;
    let result = (|| {
        if original.is_some() {
            f.set_permissions(fs::metadata(&path)?.permissions())?;
        }
        f.write_all(next.as_bytes())?;
        f.sync_all()?;
        drop(f);
        fs::rename(&tmp, &path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result?;
    Ok(if binary.is_some() {
        ConnectOutcome::Added
    } else {
        ConnectOutcome::Removed
    })
}
fn conflict() -> io::Error {
    io::Error::new(
        io::ErrorKind::AlreadyExists,
        "The deskdive entry belongs to another installation or has custom settings",
    )
}

fn our_executable(command: &str) -> bool {
    // Only the absolute command emitted by this installation is ours. A
    // wrapper can share both its basename and its arguments with DeskDive.
    let path = Path::new(command);
    path.is_absolute() && std::env::current_exe().is_ok_and(|exe| exe == path)
}

fn is_managed_standard(entry: &Value) -> bool {
    entry.as_object().is_some_and(|obj| {
        obj.len() == 2
            && obj
                .get("command")
                .and_then(Value::as_str)
                .is_some_and(our_executable)
            && obj.get("args") == Some(&json!(["mcp"]))
    })
}

fn is_managed_opencode(entry: &Value) -> bool {
    entry.as_object().is_some_and(|obj| {
        obj.len() == 2
            && obj.get("type") == Some(&json!("local"))
            && obj
                .get("command")
                .and_then(Value::as_array)
                .is_some_and(|arr| {
                    arr.len() == 2 && arr[0].as_str().is_some_and(our_executable) && arr[1] == "mcp"
                })
    })
}

fn is_managed_toml(item: &Item) -> bool {
    item.as_table_like().is_some_and(|t| {
        t.len() == 2
            && t.get("command")
                .and_then(Item::as_str)
                .is_some_and(our_executable)
            && t.get("args")
                .and_then(Item::as_value)
                .and_then(toml_edit::Value::as_array)
                .is_some_and(|arr| {
                    arr.len() == 1 && arr.get(0).and_then(|v| v.as_str()) == Some("mcp")
                })
    })
}

fn edit_json(raw: &str, key: &str, binary: Option<&str>) -> io::Result<Option<String>> {
    let mut root: Value = serde_json::from_str(raw)?;
    let map = root.as_object_mut().ok_or(io::ErrorKind::InvalidData)?;
    if let Some(command) = binary {
        let servers = map
            .entry(key)
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .ok_or(io::ErrorKind::InvalidData)?;
        if let Some(entry) = servers.get("deskdive") {
            return if is_managed_standard(entry) {
                Ok(None)
            } else {
                Err(conflict())
            };
        }
        servers.insert("deskdive".into(), json!({"command":command,"args":["mcp"]}));
    } else {
        let Some(servers) = map.get_mut(key).and_then(Value::as_object_mut) else {
            return Ok(None);
        };
        let Some(entry) = servers.get("deskdive") else {
            return Ok(None);
        };
        if !is_managed_standard(entry) {
            return Err(conflict());
        }
        servers.remove("deskdive");
        if servers.is_empty() {
            map.remove(key);
        }
    }
    Ok(Some(serde_json::to_string_pretty(&root)? + "\n"))
}

fn edit_opencode_json(raw: &str, binary: Option<&str>) -> io::Result<Option<String>> {
    let mut root: Value = serde_json::from_str(raw)?;
    let map = root.as_object_mut().ok_or(io::ErrorKind::InvalidData)?;
    if let Some(command) = binary {
        let mcp = map
            .entry("mcp")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .ok_or(io::ErrorKind::InvalidData)?;
        let servers = mcp
            .entry("servers")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .ok_or(io::ErrorKind::InvalidData)?;
        if let Some(entry) = servers.get("deskdive") {
            return if is_managed_opencode(entry) {
                Ok(None)
            } else {
                Err(conflict())
            };
        }
        servers.insert(
            "deskdive".into(),
            json!({"type":"local","command":[command,"mcp"]}),
        );
    } else {
        let Some(mcp) = map.get_mut("mcp").and_then(Value::as_object_mut) else {
            return Ok(None);
        };
        let Some(servers) = mcp.get_mut("servers").and_then(Value::as_object_mut) else {
            return Ok(None);
        };
        let Some(entry) = servers.get("deskdive") else {
            return Ok(None);
        };
        if !is_managed_opencode(entry) {
            return Err(conflict());
        }
        servers.remove("deskdive");
        if servers.is_empty() {
            mcp.remove("servers");
        }
        if mcp.is_empty() {
            map.remove("mcp");
        }
    }
    Ok(Some(serde_json::to_string_pretty(&root)? + "\n"))
}

fn edit_toml(raw: &str, binary: Option<&str>) -> io::Result<Option<String>> {
    let mut doc = raw
        .parse::<DocumentMut>()
        .map_err(|_| io::ErrorKind::InvalidData)?;
    if let Some(command) = binary {
        let servers = doc
            .entry("mcp_servers")
            .or_insert(Item::Table(Table::new()))
            .as_table_like_mut()
            .ok_or(io::ErrorKind::InvalidData)?;
        if let Some(entry) = servers.get("deskdive") {
            return if is_managed_toml(entry) {
                Ok(None)
            } else {
                Err(conflict())
            };
        }
        let mut entry = Table::new();
        entry["command"] = toml_edit::value(command);
        entry["args"] = toml_edit::value(["mcp"].into_iter().collect::<toml_edit::Array>());
        servers.insert("deskdive", Item::Table(entry));
    } else {
        let Some(servers) = doc.get_mut("mcp_servers").and_then(Item::as_table_like_mut) else {
            return Ok(None);
        };
        let Some(entry) = servers.get("deskdive") else {
            return Ok(None);
        };
        if !is_managed_toml(entry) {
            return Err(conflict());
        }
        servers.remove("deskdive");
        if servers.is_empty() {
            doc.remove("mcp_servers");
        }
    }
    Ok(Some(doc.to_string()))
}
