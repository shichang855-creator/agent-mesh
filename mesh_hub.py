#!/usr/bin/env python3
"""agent-mesh hub: the exchange node that agent sessions register with.

One small HTTP+JSON service backed by SQLite. Python >= 3.8, standard library
only, so it runs on the lab server as it is. It binds to 127.0.0.1 and is
reached through SSH port forwarding; the bearer token says which owner a
caller is, because every account on a shared server can reach localhost.
It also serves a small web page, /app, with which a person logs in from a
phone and writes to the sessions as themself (see mesh_app.html).

    mesh_hub.py serve                      run the hub
    mesh_hub.py owner add NAME             create an owner, print the token once
    mesh_hub.py owner list|disable|enable|rotate|accept ...
    mesh_hub.py owner trust|untrust NAME OTHER   OTHER's messages may wake NAME's sessions
    mesh_hub.py invite NAME [--create]     one-time code that lets a new machine or person join
    mesh_hub.py invite NAME --person       one-time code for that person's own login on the /app page
    mesh_hub.py machines NAME              machines that joined by invite; --revoke LABEL cuts one off
    mesh_hub.py sessions                   who is registered
    mesh_hub.py log [-n 50]                message audit trail

Messages are text only and are never deleted: the messages table is the audit
log. A token is stored as its SHA-256, never in clear.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.4.0"
DEFAULT_PORT = 18765
DEFAULT_DB = os.path.expanduser("~/agent_mesh/mesh.db")
ONLINE_SECS = 90          # a session is online if it was heard from this recently
ACTIVE_DAYS = 14          # older sessions drop out of lists and bare-name lookup
INVITE_MINUTES = 15       # how long an invite code can be used
INVITE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"    # no 0/O, 1/I/L
JOIN_FAILS, JOIN_WINDOW = 20, 600    # wrong codes tolerated per window (s) before joining pauses
MAX_BODY = 8000           # characters per message
PERSON_CLIENT = "me"      # the client name of a person writing as themself; agents cannot take it
APP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mesh_app.html")
RATE_N, RATE_WINDOW = 30, 600   # at most N messages per sender session per window (s)

# A name a client made up because the session has none of its own. Such a session can still
# send and receive, but it is not worth a line in everyone's list.
PLACEHOLDER_RE = re.compile(r"^(untitled|unnamed|conv)-[0-9a-z-]*$")
OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,15}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS owners(
  name TEXT PRIMARY KEY, token_sha TEXT UNIQUE NOT NULL,
  accept TEXT NOT NULL DEFAULT 'all', disabled INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, admin INTEGER NOT NULL DEFAULT 0, trusted TEXT NOT NULL DEFAULT '',
  show_default INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  owner TEXT NOT NULL, client TEXT NOT NULL, name TEXT NOT NULL, ext_id TEXT,
  host TEXT, model TEXT, cwd TEXT, note TEXT, state TEXT,
  first_seen REAL NOT NULL, last_seen REAL NOT NULL, gone INTEGER NOT NULL DEFAULT 0,
  ephemeral INTEGER NOT NULL DEFAULT 0, shown INTEGER,
  PRIMARY KEY(owner, client, name));
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
  from_owner TEXT NOT NULL, from_client TEXT NOT NULL, from_name TEXT NOT NULL,
  to_owner TEXT NOT NULL, to_client TEXT, to_name TEXT,
  body TEXT NOT NULL, reply_to INTEGER, read_ts REAL, read_by TEXT, ckey TEXT);
CREATE INDEX IF NOT EXISTS messages_unread ON messages(to_owner, read_ts);
CREATE TABLE IF NOT EXISTS tokens(
  token_sha TEXT PRIMARY KEY, owner TEXT NOT NULL, label TEXT, created REAL NOT NULL,
  person INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invites(
  code_sha TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
  used REAL, used_by TEXT, person INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(ts REAL NOT NULL, owner TEXT, kind TEXT NOT NULL, detail TEXT);
"""


class Refused(Exception):
    def __init__(self, status, message):
        Exception.__init__(self, message)
        self.status = status
        self.message = message


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def clean_name(value, what="name"):
    """A session name: any text up to 64 characters, without the address punctuation."""
    if not isinstance(value, str):
        raise Refused(400, "%s must be text" % what)
    value = re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()
    value = value.replace("/", "-").replace(":", "-").lstrip("@").strip()
    if not value:
        raise Refused(400, "%s is empty" % what)
    return value[:64]


def clean_client(value):
    value = (value or "cli").strip().lower()
    if not CLIENT_RE.match(value):
        raise Refused(400, "client must match %s" % CLIENT_RE.pattern)
    return value


def label(owner, client, name):
    if name is None:
        return "@%s" % owner
    return "%s/%s:%s" % (owner, client, name)


class Store:
    def __init__(self, path):
        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder):
            os.makedirs(folder, mode=0o700)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.arrived = threading.Condition(self.lock)   # notified whenever a message is stored
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            have = [row[1] for row in self.db.execute("PRAGMA table_info(sessions)")]
            if "ephemeral" not in have:      # database created before this column existed
                self.db.execute("ALTER TABLE sessions ADD COLUMN ephemeral INTEGER NOT NULL DEFAULT 0")
            have = [row[1] for row in self.db.execute("PRAGMA table_info(messages)")]
            if "ckey" not in have:           # the sender's own key for a message, see send()
                self.db.execute("ALTER TABLE messages ADD COLUMN ckey TEXT")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS messages_ckey ON "
                            "messages(from_owner, from_client, from_name, ckey) WHERE ckey IS NOT NULL")
            have = [row[1] for row in self.db.execute("PRAGMA table_info(owners)")]
            if "admin" not in have:          # the first owner of a hub administers it
                self.db.execute("ALTER TABLE owners ADD COLUMN admin INTEGER NOT NULL DEFAULT 0")
                self.db.execute("UPDATE owners SET admin=1 WHERE name=(SELECT name FROM owners ORDER BY created LIMIT 1)")
            have = [row[1] for row in self.db.execute("PRAGMA table_info(owners)")]
            if "trusted" not in have:        # other owners whose messages may wake this owner's sessions
                self.db.execute("ALTER TABLE owners ADD COLUMN trusted TEXT NOT NULL DEFAULT ''")
            if "show_default" not in [row[1] for row in self.db.execute("PRAGMA table_info(owners)")]:
                # who else sees an owner's sessions: nobody unless the owner says so, per session or for all
                self.db.execute("ALTER TABLE owners ADD COLUMN show_default INTEGER NOT NULL DEFAULT 0")
            if "shown" not in [row[1] for row in self.db.execute("PRAGMA table_info(sessions)")]:
                self.db.execute("ALTER TABLE sessions ADD COLUMN shown INTEGER")     # NULL: follow the owner's default
            for table in ("tokens", "invites"):      # a person's own login, as opposed to a machine's
                have = [row[1] for row in self.db.execute("PRAGMA table_info(%s)" % table)]
                if "person" not in have:
                    self.db.execute("ALTER TABLE %s ADD COLUMN person INTEGER NOT NULL DEFAULT 0" % table)
            self.db.commit()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    # ---- owners -------------------------------------------------------------
    def owner_for(self, token):
        with self.lock:
            row = self.db.execute(
                "SELECT name, disabled, accept, admin, 0 AS person FROM owners WHERE token_sha=?",
                (sha(token),)).fetchone()
            if row is None:      # a token a machine got by joining with an invite code
                row = self.db.execute(
                    "SELECT o.name, o.disabled, o.accept, o.admin, t.person FROM tokens t JOIN owners o ON o.name=t.owner "
                    "WHERE t.token_sha=?", (sha(token),)).fetchone()
        if row is None:
            return None
        return dict(row)

    def event(self, owner, kind, detail=""):
        with self.lock:
            self.db.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), owner, kind, detail[:500]))
            self.db.commit()

    def add_owner(self, name):
        if not OWNER_RE.match(name):
            raise Refused(400, "owner name must match %s" % OWNER_RE.pattern)
        token = secrets.token_urlsafe(32)
        with self.lock:
            if self.db.execute("SELECT 1 FROM owners WHERE name=?", (name,)).fetchone():
                raise Refused(409, "owner %s already exists (use rotate for a new token)" % name)
            first = self.db.execute("SELECT COUNT(*) FROM owners").fetchone()[0] == 0
            self.db.execute("INSERT INTO owners(name, token_sha, created, admin) VALUES(?,?,?,?)",
                            (name, sha(token), time.time(), 1 if first else 0))
            self.db.commit()
        self.event(name, "owner-add")
        return token

    def rotate_owner(self, name):
        """A new first token; every token handed out through invites stops working too."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            done = self.db.execute("UPDATE owners SET token_sha=? WHERE name=?", (sha(token), name)).rowcount
            self.db.execute("DELETE FROM tokens WHERE owner=?", (name,))
            self.db.commit()
        if not done:
            raise Refused(404, "no owner %s" % name)
        self.event(name, "owner-rotate")
        return token

    # ---- joining with an invite code ---------------------------------------------
    @staticmethod
    def _code_key(code):
        return sha(re.sub(r"[^A-Z0-9]", "", str(code).upper()))

    def invite(self, owner, minutes=None, create=False, person=False):
        """A one-time code for this owner. Whoever presents it once, before it expires, gets a
        token of their own for the owner; the code itself is stored only as a hash. A code made
        with person=True gives a token that speaks as the owner in person, not as a session."""
        minutes = max(1, min(int(minutes or INVITE_MINUTES), 24 * 60))
        with self.lock:
            known = self.db.execute("SELECT disabled FROM owners WHERE name=?", (owner,)).fetchone()
        if known is None:
            if not create:
                raise Refused(404, "no owner %s (add --create to make one)" % owner)
            self.add_owner(owner)       # its first token is discarded: the person joins with the code
        elif known["disabled"]:
            raise Refused(403, "owner %s is disabled" % owner)
        raw = "".join(secrets.choice(INVITE_ALPHABET) for _ in range(12))
        code = "-".join(raw[i:i + 4] for i in (0, 4, 8))
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM invites WHERE expires<? OR used IS NOT NULL", (now - 86400,))
            self.db.execute("INSERT INTO invites(code_sha, owner, created, expires, person) VALUES(?,?,?,?,?)",
                            (self._code_key(code), owner, now, now + minutes * 60, 1 if person else 0))
            self.db.commit()
        self.event(owner, "invite", "%d min%s" % (minutes, ", person" if person else ""))
        return {"code": code, "owner": owner, "minutes": minutes, "person": bool(person)}

    def join(self, code, label, person=False):
        now = time.time()
        with self.lock:
            fails = self.db.execute("SELECT COUNT(*) FROM events WHERE kind='join-fail' AND ts>?",
                                    (now - JOIN_WINDOW,)).fetchone()[0]
            if fails >= JOIN_FAILS:
                raise Refused(429, "too many wrong invite codes; joining is paused for a few minutes")
            row = self.db.execute("SELECT owner, expires, used, person FROM invites WHERE code_sha=?",
                                  (self._code_key(code),)).fetchone()
            if row is None or row["used"] is not None or row["expires"] < now:
                why = "unknown" if row is None else "used" if row["used"] is not None else "expired"
                self.db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, None, "join-fail", why))
                self.db.commit()
                raise Refused(403, "this invite code is %s; ask for a new one" % (
                    "not known" if row is None else "already used" if why == "used" else "expired"))
            if bool(row["person"]) != bool(person):      # the wrong door; the code stays usable
                raise Refused(403, "this code is for a person's own login: open the hub's /app page with it"
                              if row["person"] else
                              "this code lets a machine join; a person's own login needs one made with --person")
            token = secrets.token_urlsafe(32)
            label = re.sub(r"[\x00-\x1f\x7f]", " ", str(label or ""))[:80]
            self.db.execute("UPDATE invites SET used=?, used_by=? WHERE code_sha=?",
                            (now, label, self._code_key(code)))
            self.db.execute("INSERT INTO tokens(token_sha, owner, label, created, person) VALUES(?,?,?,?,?)",
                            (sha(token), row["owner"], label, now, row["person"]))
            self.db.commit()
        self.event(row["owner"], "join", label + (" (person)" if row["person"] else ""))
        return {"owner": row["owner"], "token": token, "person": bool(row["person"])}

    def leave(self, token):
        """Withdraw the token a device joined with, when its user logs out there."""
        with self.lock:
            done = self.db.execute("DELETE FROM tokens WHERE token_sha=?", (sha(token),)).rowcount
            self.db.commit()
        return done

    def trusted(self, owner):
        """The other owners this owner has named as close collaborators."""
        with self.lock:
            row = self.db.execute("SELECT trusted FROM owners WHERE name=?", (owner,)).fetchone()
        return [name for name in (row["trusted"] if row else "").split(",") if name]

    def trust(self, owner, other, on=True):
        """Name (or stop naming) another owner as a close collaborator: their messages count
        like the owner's own when deciding whether to wake a session, and are shown under a
        rule that lets the session answer without waiting for its user."""
        other = str(other or "").strip().lower()
        with self.lock:
            if on:
                if other == owner:
                    raise Refused(400, "that is yourself; your own sessions are trusted already")
                if not self.db.execute("SELECT 1 FROM owners WHERE name=?", (other,)).fetchone():
                    raise Refused(404, "no owner %s" % other)
            names = [name for name in self.trusted(owner) if name != other]
            if on:
                names.append(other)
            self.db.execute("UPDATE owners SET trusted=? WHERE name=?", (",".join(sorted(names)), owner))
            self.db.commit()
        self.event(owner, "trust" if on else "untrust", other)
        return sorted(names)

    def visibility(self, owner, default=None, client=None, name=None, show="keep"):
        """Read or change who else sees this owner's sessions: `default` for all of them,
        `show` (True, False, or None to follow the default again) for one session."""
        with self.lock:
            if default is not None:
                self.db.execute("UPDATE owners SET show_default=? WHERE name=?", (1 if default else 0, owner))
            if name is not None and show != "keep":
                done = self.db.execute("UPDATE sessions SET shown=? WHERE owner=? AND client=? AND name=?",
                                       (None if show is None else 1 if show else 0, owner, client, name)).rowcount
                if not done:
                    raise Refused(404, "no session %s" % label(owner, client, name))
            self.db.commit()
            base = bool(self.db.execute("SELECT show_default FROM owners WHERE name=?", (owner,)).fetchone()[0])
        if default is not None or (name is not None and show != "keep"):
            self.event(owner, "visibility", "default=%s %s show=%s" % (default, label(owner, client, name) if name else "", show))
        mine = [item for item in self.sessions(viewer=owner) if item["owner"] == owner]
        return {"default": base, "sessions": [{"label": item["label"], "public": item["public"]} for item in mine]}

    def set_owner(self, name, **fields):
        with self.lock:
            for key, value in fields.items():
                if key not in ("disabled", "accept"):
                    raise Refused(400, "cannot set %s" % key)
                done = self.db.execute("UPDATE owners SET %s=? WHERE name=?" % key, (value, name)).rowcount
                if not done:
                    raise Refused(404, "no owner %s" % name)
            self.db.commit()
        self.event(name, "owner-set", json.dumps(fields))

    # ---- sessions -----------------------------------------------------------
    def register(self, owner, client, name, info):
        """Upsert a session. The native session id (ext_id) is what stays the same when the
        user renames a conversation, so a new name under a known ext_id is a rename: the row
        and its unread mail move to the new name. info["offline"] records a session that
        exists but is not connected (pre-registration), without marking it online.
        info["ephemeral"] says how the session is listed: 0 a named session, listed while it
        is recent; 1 a passing one (a headless run, an auto-titled conversation, a person at a
        terminal), listed only while online; 2 one with no name at all, not listed."""
        now = time.time()
        ext = info.get("ext_id")
        offline = bool(info.get("offline"))
        try:
            brief = max(0, min(int(info.get("ephemeral") or 0), 2))
        except (TypeError, ValueError):
            brief = 1
        if PLACEHOLDER_RE.match(name):
            brief = 2
        with self.lock:
            if ext:
                old = self.db.execute(
                    "SELECT name FROM sessions WHERE owner=? AND client=? AND ext_id=? AND name<>?",
                    (owner, client, ext, name)).fetchone()
                if old:
                    self._rename(owner, client, old["name"], name)
            had = self.db.execute("SELECT 1 FROM sessions WHERE owner=? AND client=? AND name=?",
                                  (owner, client, name)).fetchone()
            if had and offline:
                self.db.execute("UPDATE sessions SET ext_id=COALESCE(?, ext_id) "
                                "WHERE owner=? AND client=? AND name=?", (ext, owner, client, name))
            elif had:
                self.db.execute(
                    "UPDATE sessions SET ext_id=COALESCE(?, ext_id), host=?, model=?, cwd=?, "
                    "note=COALESCE(?, note), state=?, last_seen=?, gone=0, ephemeral=? "
                    "WHERE owner=? AND client=? AND name=?",
                    (ext, info.get("host"), info.get("model"), info.get("cwd"), info.get("note"),
                     info.get("state"), now, brief, owner, client, name))
            else:
                self.db.execute(
                    "INSERT INTO sessions(owner, client, name, ext_id, host, model, cwd, note, state,"
                    " first_seen, last_seen, gone, ephemeral) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (owner, client, name, ext, info.get("host"), info.get("model"), info.get("cwd"),
                     info.get("note"), info.get("state"), now, now, 1 if offline else 0, brief))
            self.db.commit()
        if not had:
            self.event(owner, "session-new", label(owner, client, name))

    def _rename(self, owner, client, old, new):
        self.db.execute("UPDATE messages SET to_name=? WHERE to_owner=? AND to_client=? AND to_name=? "
                        "AND read_ts IS NULL", (new, owner, client, old))
        taken = self.db.execute("SELECT 1 FROM sessions WHERE owner=? AND client=? AND name=?",
                                (owner, client, new)).fetchone()
        if taken:
            self.db.execute("DELETE FROM sessions WHERE owner=? AND client=? AND name=?", (owner, client, old))
        else:
            self.db.execute("UPDATE sessions SET name=? WHERE owner=? AND client=? AND name=?",
                            (new, owner, client, old))
        self.db.commit()
        self.event(owner, "session-rename", "%s -> %s" % (label(owner, client, old), label(owner, client, new)))

    def heartbeat(self, owner, client, name, state=None, note=None):
        with self.lock:
            done = self.db.execute(
                "UPDATE sessions SET last_seen=?, gone=0, state=COALESCE(?, state), note=COALESCE(?, note) "
                "WHERE owner=? AND client=? AND name=?",
                (time.time(), state, note, owner, client, name)).rowcount
            self.db.commit()
        if not done:
            raise Refused(409, "not registered")

    def bye(self, owner, client, name):
        with self.lock:
            self.db.execute("UPDATE sessions SET gone=1 WHERE owner=? AND client=? AND name=?",
                            (owner, client, name))
            self.db.commit()

    def sessions(self, everything=False, me=None, viewer=None):
        """The list as shown: named sessions seen recently, passing ones while online, and
        always the caller's own row (me = (owner, client, name)). With `viewer` (an owner),
        other owners' sessions are left out unless their owner lets others see them, and each
        row says in `public` whether others see it."""
        now = time.time()
        with self.lock:
            rows = self.db.execute("SELECT * FROM sessions ORDER BY owner, client, name").fetchall()
            open_by_default = {r["name"]: bool(r["show_default"]) for r in self.db.execute("SELECT name, show_default FROM owners")}
        out = []
        for row in rows:
            item = dict(row)
            item["public"] = bool(row["shown"]) if row["shown"] is not None else open_by_default.get(row["owner"], False)
            item.pop("shown")
            if viewer is not None and row["owner"] != viewer and not item["public"]:
                continue
            item["online"] = (not row["gone"]) and now - row["last_seen"] < ONLINE_SECS
            item["idle_secs"] = int(now - row["last_seen"])
            item["label"] = label(row["owner"], row["client"], row["name"])
            item.pop("gone")
            item["ephemeral"] = int(row["ephemeral"])
            mine = me is not None and (row["owner"], row["client"], row["name"]) == tuple(me)
            if row["ephemeral"] >= 2:
                shown = False
            elif row["ephemeral"] == 1:
                shown = item["online"]
            else:
                shown = now - row["last_seen"] < ACTIVE_DAYS * 86400
            if everything or mine or shown:
                out.append(item)
        return out

    def resolve(self, sender_owner, to):
        """Turn an address into (owner, client, name). name None means 'any session of that owner'."""
        if not isinstance(to, str) or not to.strip():
            raise Refused(400, "to is empty")
        to = to.strip()
        with self.lock:
            owners = [r["name"] for r in self.db.execute("SELECT name FROM owners WHERE disabled=0")]
        if to.startswith("@"):
            if to[1:] not in owners:
                raise Refused(404, "no owner %s; owners: %s" % (to[1:], ", ".join(owners)))
            return to[1:], None, None
        owner = client = None
        rest = to
        if "/" in rest:
            owner, rest = rest.split("/", 1)
        if ":" in rest:
            client, rest = rest.split(":", 1)
        name = rest.strip()
        # A full address reaches any session, so a reply finds a sender that keeps itself off
        # other people's lists; anything shorter is looked up only among what the sender can see.
        seen_by = None if (owner and client) else sender_owner
        everyone = self.sessions(everything=True, viewer=seen_by)
        recent = self.sessions(viewer=sender_owner)       # what the list shows; searched first

        def pick(pool, exact):
            found = []
            for item in pool:
                same = item["name"] == name if exact else item["name"].lower() == name.lower()
                if same and (owner is None or item["owner"] == owner) and (client is None or item["client"] == client):
                    found.append(item)
            return found

        found = []
        for pool in (recent, everyone):
            for exact in (True, False):
                found = pick(pool, exact)
                if owner is None and found:
                    mine = [item for item in found if item["owner"] == sender_owner]
                    found = mine or found
                if found:
                    break
            if found:
                break
        if not found:
            known = ", ".join(item["label"] for item in recent) or "(none yet)"
            raise Refused(404, "no session matches %r; known sessions: %s" % (to, known))
        if len(found) > 1:
            raise Refused(409, "%r matches several sessions, use the full address: %s"
                          % (to, ", ".join(item["label"] for item in found
                                           if item["owner"] == sender_owner or item["public"])))
        return found[0]["owner"], found[0]["client"], found[0]["name"]

    # ---- messages -----------------------------------------------------------
    def _reachable(self, to_owner, to_client, to_name):
        for item in self.sessions():
            if item["owner"] == to_owner and item["online"] and (
                    to_name is None or (item["client"], item["name"]) == (to_client, to_name)):
                return True
        return False

    def send(self, owner, client, name, to, body, reply_to=None, key=None):
        """Store a message. `key` is the sender's own id for it: a sender whose request got
        through but whose reply was lost can repeat the call with the same key and gets the
        first result back instead of a second copy of the message."""
        key = re.sub(r"[^A-Za-z0-9_-]", "", str(key))[:64] if key else None
        if key:
            with self.lock:
                first = self.db.execute(
                    "SELECT id, to_owner, to_client, to_name FROM messages WHERE from_owner=? AND from_client=? "
                    "AND from_name=? AND ckey=?", (owner, client, name, key)).fetchone()
            if first:
                return {"id": first["id"], "to": label(first["to_owner"], first["to_client"], first["to_name"]),
                        "online": self._reachable(first["to_owner"], first["to_client"], first["to_name"]),
                        "duplicate": True}
        if not isinstance(body, str) or not body.strip():
            raise Refused(400, "message text is empty")
        if len(body) > MAX_BODY:
            raise Refused(413, "message is %d characters, the limit is %d; send a summary and a file path instead"
                          % (len(body), MAX_BODY))
        if reply_to is not None:
            digits = re.sub(r"\D", "", str(reply_to))
            reply_to = int(digits) if digits else None
        to_owner, to_client, to_name = self.resolve(owner, to)
        if (to_owner, to_client, to_name) == (owner, client, name):
            raise Refused(400, "that address is this session itself")
        now = time.time()
        with self.lock:
            accept = self.db.execute("SELECT accept, disabled FROM owners WHERE name=?", (to_owner,)).fetchone()
            if accept is None or accept["disabled"]:
                raise Refused(404, "owner %s is not active" % to_owner)
            allowed = accept["accept"].strip()
            if to_owner != owner and allowed != "all":
                if allowed == "owner" or owner not in [x.strip() for x in allowed.split(",")]:
                    self.event(owner, "send-denied", label(to_owner, to_client, to_name))
                    raise Refused(403, "%s does not accept messages from %s" % (to_owner, owner))
            recent = self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE from_owner=? AND from_client=? AND from_name=? AND ts>?",
                (owner, client, name, now - RATE_WINDOW)).fetchone()[0]
            if recent >= RATE_N:
                self.event(owner, "rate-limited", label(owner, client, name))
                raise Refused(429, "this session sent %d messages in the last %d minutes; stop and wait for your user"
                              % (recent, RATE_WINDOW // 60))
            cur = self.db.execute(
                "INSERT INTO messages(ts, from_owner, from_client, from_name, to_owner, to_client, to_name, body, reply_to, ckey)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (now, owner, client, name, to_owner, to_client, to_name, body, reply_to, key))
            self.db.commit()
            mid = cur.lastrowid
            self.arrived.notify_all()
        return {"id": mid, "to": label(to_owner, to_client, to_name),
                "online": self._reachable(to_owner, to_client, to_name)}

    def _unread_where(self, own_only):
        # mail for this session, or mail for "any session of this owner" that this session did not send
        clause = ("to_owner=? AND read_ts IS NULL AND ((to_client=? AND to_name=?) OR "
                  "(to_name IS NULL AND NOT (from_owner=? AND from_client=? AND from_name=?)))")
        if own_only:       # the owner's own sessions, and the owners named as close collaborators
            clause += (" AND (from_owner=to_owner OR instr(',' || (SELECT trusted FROM owners WHERE name=to_owner)"
                       " || ',', ',' || from_owner || ',') > 0)")
        return clause

    def unread(self, owner, client, name):
        key = (owner, client, name, owner, client, name)
        with self.lock:
            total = self.db.execute("SELECT COUNT(*) FROM messages WHERE " + self._unread_where(False),
                                    key).fetchone()[0]
            own = self.db.execute("SELECT COUNT(*) FROM messages WHERE " + self._unread_where(True),
                                  key).fetchone()[0]
        return {"unread": total, "unread_own": own}

    def wait(self, owner, client, name, own_only=False, timeout=25, after=None):
        """Block until this session has unread mail or the timeout passes (long polling). With
        `after`, only mail newer than that message id counts: a reader that keeps mail unread
        until its user has looked at it would otherwise be answered at once, every time."""
        timeout = max(0.0, min(float(timeout or 25), 25.0))
        deadline = time.time() + timeout
        want = "unread_own" if own_only else "unread"
        try:
            after = int(after) if after is not None else None
        except (TypeError, ValueError):
            after = None
        with self.arrived:
            while True:
                counts = self.unread(owner, client, name)
                fresh = counts[want]
                if after is not None and fresh:
                    fresh = self.db.execute(
                        "SELECT COUNT(*) FROM messages WHERE id>? AND " + self._unread_where(own_only),
                        (after, owner, client, name, owner, client, name)).fetchone()[0]
                left = deadline - time.time()
                if fresh > 0 or left <= 0:
                    counts["new"] = fresh
                    return counts
                self.arrived.wait(left)

    def inbox(self, owner, client, name, peek=False, own_only=False, limit=20):
        limit = max(1, min(int(limit or 20), 100))
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM messages WHERE " + self._unread_where(own_only) + " ORDER BY id LIMIT ?",
                (owner, client, name, owner, client, name, limit)).fetchall()
            if rows and not peek:
                self.db.executemany("UPDATE messages SET read_ts=?, read_by=? WHERE id=?",
                                    [(time.time(), label(owner, client, name), r["id"]) for r in rows])
                self.db.commit()
        return self._messages(rows, owner)

    def ack(self, owner, client, name, ids):
        """Mark as read the messages a client looked at with peek and has now handed over."""
        ids = [int(i) for i in (ids or []) if str(i).isdigit()][:200]
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self.lock:
            done = self.db.execute(
                "UPDATE messages SET read_ts=?, read_by=? WHERE id IN (%s) AND %s" % (marks, self._unread_where(False)),
                [time.time(), label(owner, client, name)] + ids + [owner, client, name, owner, client, name]).rowcount
            self.db.commit()
        return done

    def history(self, owner, client, name, other=None, limit=20):
        limit = max(1, min(int(limit or 20), 200))
        sql = ("SELECT * FROM messages WHERE ((from_owner=? AND from_client=? AND from_name=?) OR "
               "(to_owner=? AND ((to_client=? AND to_name=?) OR to_name IS NULL)))")
        args = [owner, client, name, owner, client, name]
        if other:
            like = "%" + str(other).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql += (" AND ((from_owner || '/' || from_client || ':' || from_name) LIKE ? ESCAPE '\\' OR "
                    "(to_owner || '/' || COALESCE(to_client, '') || ':' || COALESCE(to_name, '')) LIKE ? ESCAPE '\\')")
            args += [like, like]
        with self.lock:
            rows = self.db.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
        return self._messages(list(reversed(rows)), owner)

    def _messages(self, rows, reader):
        """Messages as the reader gets them, each marked if a collaborator of the reader sent it."""
        close = set(self.trusted(reader))
        out = [self._message(row) for row in rows]
        for item in out:
            item["from_trusted"] = item["from_owner"] != reader and item["from_owner"] in close
        return out

    @staticmethod
    def _message(row):
        return {"id": row["id"], "ts": row["ts"],
                "from": label(row["from_owner"], row["from_client"], row["from_name"]),
                "from_owner": row["from_owner"],
                "from_person": row["from_client"] == PERSON_CLIENT,   # the owner in person, see route()
                "to": label(row["to_owner"], row["to_client"], row["to_name"]),
                "body": row["body"], "reply_to": row["reply_to"],
                "read": row["read_ts"] is not None}


_page = {}
_icons = {}
MANIFEST = {
    "name": "mesh", "short_name": "mesh", "start_url": "/app/", "scope": "/app/", "display": "standalone",
    "background_color": "#14171a", "theme_color": "#14171a",
    "icons": [{"src": "/app/icon-%d.png" % n, "sizes": "%dx%d" % (n, n), "type": "image/png",
               "purpose": "any maskable"} for n in (192, 512)],
}
WORKER = ('self.addEventListener("install", () => self.skipWaiting());\n'
          'self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));\n'
          'self.addEventListener("fetch", () => {});\n')


def app_page():
    """The page a person opens on a phone, and the Content-Security-Policy sent with it: only
    the one script and the one style sheet in the file run, and the page talks to this hub only."""
    mtime = os.stat(APP_FILE).st_mtime
    if _page.get("mtime") != mtime:
        with open(APP_FILE, encoding="utf-8") as fh:
            html = fh.read().replace("\r\n", "\n")      # the browser hashes what it parsed, with plain newlines

        def digest(tag):
            found = re.search(r"<%s>(.*?)</%s>" % (tag, tag), html, re.S)
            if not found:
                return "'none'"
            return "'sha256-%s'" % base64.b64encode(hashlib.sha256(found.group(1).encode()).digest()).decode()
        _page.update(mtime=mtime, body=html.encode(), policy=(
            "default-src 'none'; script-src %s; style-src %s; connect-src 'self'; img-src 'self' data:; "
            "manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            % (digest("script"), digest("style"))))
    return _page["body"], _page["policy"]


def icon_png(size):
    """The app icon, drawn here so the hub needs no image file: three linked dots on a square."""
    if size not in _icons:
        ground, ink = (0x14, 0x3d, 0x3a), (0xf4, 0xf1, 0xea)
        dots = [(0.5, 0.29), (0.29, 0.67), (0.71, 0.67)]
        links = [(dots[0], dots[1]), (dots[1], dots[2]), (dots[2], dots[0])]
        edge = 1.5 / size

        def cover(x, y):
            near = min(((x - a) ** 2 + (y - b) ** 2) ** 0.5 - 0.085 for a, b in dots)
            for (ax, ay), (bx, by) in links:
                t = ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)
                t = max(0.0, min(1.0, t))
                near = min(near, ((x - ax - t * (bx - ax)) ** 2 + (y - ay - t * (by - ay)) ** 2) ** 0.5 - 0.02)
            return max(0.0, min(1.0, 0.5 - near / edge))

        rows = bytearray()
        for j in range(size):
            rows.append(0)
            y = (j + 0.5) / size
            if not 0.18 < y < 0.78:
                rows.extend(bytes(ground) * size)
                continue
            for i in range(size):
                k = cover((i + 0.5) / size, y)
                rows.extend(int(round(g + (c - g) * k)) for g, c in zip(ground, ink))

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
        _icons[size] = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                        + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))
    return _icons[size]


class Handler(BaseHTTPRequestHandler):
    server_version = "agent-mesh/" + VERSION
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, fmt, *args):
        pass

    def reply(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve(self, kind, data, **headers):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        icon = re.match(r"^/app/icon-(180|192|512)\.png$", path)
        try:
            if path == "/health":
                self.reply(200, {"ok": True, "service": "agent-mesh", "version": VERSION, "time": time.time()})
            elif path in ("/", "/app"):
                self.send_response(302)
                self.send_header("Location", "/app/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/app/":
                body, policy = app_page()
                self.serve("text/html; charset=utf-8", body, Content_Security_Policy=policy,
                           Cache_Control="no-cache", Referrer_Policy="no-referrer")
            elif path == "/app/manifest.webmanifest":
                self.serve("application/manifest+json", json.dumps(MANIFEST).encode(), Cache_Control="no-cache")
            elif path == "/app/sw.js":
                self.serve("text/javascript; charset=utf-8", WORKER.encode(), Cache_Control="no-cache")
            elif icon:
                self.serve("image/png", icon_png(int(icon.group(1))), Cache_Control="max-age=86400")
            else:
                self.reply(404, {"error": "not found"})
        except OSError:        # the page file is not next to the hub
            self.reply(404, {"error": "mesh_app.html is not installed next to the hub"})

    def do_POST(self):
        store = self.server.store
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise Refused(400, "bad Content-Length")
            if length < 0 or length > 65536:
                raise Refused(413, "request must be 0 to 65536 bytes")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                req = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                raise Refused(400, "body is not JSON")
            if not isinstance(req, dict):
                raise Refused(400, "body must be a JSON object")
            if self.path == "/v1/join":
                self.reply(200, store.join(req.get("code"), req.get("label"), bool(req.get("person"))))
                return
            auth = self.headers.get("Authorization") or ""
            who = store.owner_for(auth[7:].strip()) if auth.startswith("Bearer ") else None
            if who is not None:
                who["token"] = auth[7:].strip()
            if who is None:
                store.event(None, "auth-fail", self.path)
                raise Refused(401, "unknown token")
            if who["disabled"]:
                raise Refused(403, "this owner is disabled")
            self.reply(200, self.route(store, who, req))
        except Refused as err:
            self.reply(err.status, {"error": err.message})
        except Exception as err:  # keep the hub alive; report the failure to the caller
            sys.stderr.write("%s %s: %r\n" % (time.strftime("%F %T"), self.path, err))
            self.reply(500, {"error": "hub error: %s" % err})

    def route(self, store, who, req):
        owner = who["name"]
        path = self.path
        # A token from a person's own login always speaks as the client "me", and no other token
        # can: that name on a message is the hub's word that the owner wrote it in person.
        person = bool(who["person"])
        if not person and str(req.get("client") or "").strip().lower() == PERSON_CLIENT:
            raise Refused(403, "the client name %r is kept for a person's own login" % PERSON_CLIENT)
        if person:
            req["client"] = PERSON_CLIENT
        if path == "/v1/whoami":
            return {"owner": owner, "accept": who["accept"], "admin": bool(who["admin"]), "person": person,
                    "version": VERSION}
        if path == "/v1/logout":
            return {"withdrawn": store.leave(who["token"])}
        if path == "/v1/sessions":
            me = None
            if req.get("as"):
                me = (owner, clean_client(req.get("client")), clean_name(req.get("as"), "as"))
            found = store.sessions(everything=bool(req.get("all")), me=me, viewer=owner)
            close = set(store.trusted(owner))
            for item in found:
                item["trusted"] = item["owner"] in close
                if item["owner"] != owner:      # where and on what a session runs is its owner's business
                    item["ext_id"] = item["cwd"] = item["model"] = None
            return {"sessions": found, "now": time.time()}
        if path == "/v1/visibility":
            default = req.get("default")
            if default is not None and not isinstance(default, bool):
                raise Refused(400, "default is true or false")
            if req.get("session") is not None:
                show = req.get("show", "keep")
                if show not in (True, False, None, "keep"):
                    raise Refused(400, "show is true, false or null")
                return store.visibility(owner, default, clean_client(req.get("client")), clean_name(req.get("session"), "session"), show)
            return store.visibility(owner, default)
        if path == "/v1/invite":
            other = str(req.get("owner") or "").strip()
            as_person = bool(req.get("person"))
            if as_person and not person:
                # otherwise any session could give itself the owner's voice
                raise Refused(403, "a code for a person's own login is made on the hub (mesh_hub.py invite NAME "
                                   "--person) or from a device where that person is logged in")
            if other and other != owner:        # a code for another person: the hub's admin only
                if not who["admin"]:
                    raise Refused(403, "only the hub's admin can invite another person")
                return store.invite(other, req.get("minutes"), create=True, person=as_person)
            return store.invite(owner, req.get("minutes"), person=as_person)
        if path == "/v1/trust":
            if req.get("add"):
                return {"trusted": store.trust(owner, req.get("add"))}
            if req.get("remove"):
                return {"trusted": store.trust(owner, req.get("remove"), on=False)}
            return {"trusted": store.trusted(owner)}
        if path == "/v1/policy":
            accept = str(req.get("accept") or "").strip()
            if not accept:
                raise Refused(400, "accept is 'all', 'owner', or a comma-separated list of owners")
            store.set_owner(owner, accept=accept)
            return {"owner": owner, "accept": accept}
        client = clean_client(req.get("client"))
        name = clean_name(req.get("as"), "as")
        if path == "/v1/register":
            info = {k: (str(req[k])[:300] if req.get(k) is not None else None)
                    for k in ("host", "model", "cwd", "note", "state", "ext_id")}
            info["offline"] = bool(req.get("offline"))
            info["ephemeral"] = req.get("ephemeral")
            store.register(owner, client, name, info)
            out = store.unread(owner, client, name)
            out.update(owner=owner, label=label(owner, client, name))
            return out
        if path == "/v1/heartbeat":
            state = str(req["state"])[:40] if req.get("state") is not None else None
            note = str(req["note"])[:300] if req.get("note") is not None else None
            store.heartbeat(owner, client, name, state, note)
            return store.unread(owner, client, name)
        if path == "/v1/wait":
            try:
                store.heartbeat(owner, client, name)
            except Refused:
                store.register(owner, client, name, {"ephemeral": True})
            counts = store.wait(owner, client, name, bool(req.get("own_only")), req.get("timeout"), req.get("after"))
            store.heartbeat(owner, client, name)
            return counts
        if path == "/v1/bye":
            store.bye(owner, client, name)
            return {"ok": True}
        if path == "/v1/send":
            return store.send(owner, client, name, req.get("to"), req.get("body"), req.get("reply_to"), req.get("key"))
        if path == "/v1/inbox":
            messages = store.inbox(owner, client, name, bool(req.get("peek")),
                                   bool(req.get("own_only")), req.get("limit"))
            out = store.unread(owner, client, name)
            out["messages"] = messages
            return out
        if path == "/v1/ack":
            done = store.ack(owner, client, name, req.get("ids"))
            out = store.unread(owner, client, name)
            out["acked"] = done
            return out
        if path == "/v1/history":
            return {"messages": store.history(owner, client, name, req.get("with"), req.get("limit"))}
        raise Refused(404, "no such endpoint")


def stamp(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def main():
    ap = argparse.ArgumentParser(description="agent-mesh hub")
    ap.add_argument("--db", default=os.environ.get("MESH_DB", DEFAULT_DB))
    sub = ap.add_subparsers(dest="cmd")
    serve = sub.add_parser("serve")
    serve.add_argument("--bind", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    owner = sub.add_parser("owner")
    owner.add_argument("action", choices=["add", "list", "disable", "enable", "rotate", "accept", "trust", "untrust"])
    owner.add_argument("name", nargs="?")
    owner.add_argument("value", nargs="?")
    invite = sub.add_parser("invite", help="print a one-time code that lets a new machine or person join")
    invite.add_argument("name")
    invite.add_argument("--create", action="store_true", help="make the owner if it does not exist")
    invite.add_argument("--minutes", type=int, default=INVITE_MINUTES)
    invite.add_argument("--person", action="store_true",
                        help="a code for the person's own login on the /app page, not for a machine")
    machines = sub.add_parser("machines", help="machines that joined an owner by invite code")
    machines.add_argument("name")
    machines.add_argument("--revoke", metavar="LABEL", help="withdraw the token(s) of the machine with this label")
    sub.add_parser("sessions")
    forget = sub.add_parser("forget", help="remove a session from the list (its messages stay in the log)")
    forget.add_argument("labels", nargs="+", help="owner/client:name")
    log = sub.add_parser("log")
    log.add_argument("-n", type=int, default=50)
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 2
    store = Store(args.db)
    try:
        if args.cmd == "serve":
            httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
            httpd.daemon_threads = True
            httpd.store = store
            sys.stderr.write("%s agent-mesh hub %s on %s:%d, db %s\n"
                             % (time.strftime("%F %T"), VERSION, args.bind, args.port, args.db))
            sys.stderr.flush()
            httpd.serve_forever()
        elif args.cmd == "owner":
            if args.action == "list":
                for row in store.db.execute("SELECT * FROM owners ORDER BY name"):
                    joined = store.db.execute("SELECT COUNT(*) FROM tokens WHERE owner=?", (row["name"],)).fetchone()[0]
                    print("%-16s accept=%-12s %s created %s, %d machine(s) joined by invite%s%s" % (
                        row["name"], row["accept"], "DISABLED" if row["disabled"] else "active  ",
                        stamp(row["created"]), joined, "  [admin]" if row["admin"] else "",
                        "  trusts " + row["trusted"] if row["trusted"] else ""))
                return 0
            if not args.name:
                print("owner name needed", file=sys.stderr)
                return 2
            if args.action == "add":
                print(store.add_owner(args.name))
            elif args.action == "rotate":
                print(store.rotate_owner(args.name))
            elif args.action in ("disable", "enable"):
                store.set_owner(args.name, disabled=1 if args.action == "disable" else 0)
            elif args.action == "accept":
                if not args.value:
                    print("policy needed: all | owner | name1,name2", file=sys.stderr)
                    return 2
                store.set_owner(args.name, accept=args.value)
            elif args.action in ("trust", "untrust"):
                if not args.value:
                    print("name the other owner", file=sys.stderr)
                    return 2
                print("%s trusts: %s" % (args.name, ", ".join(store.trust(args.name, args.value, args.action == "trust")) or "(nobody)"))
        elif args.cmd == "invite":
            made = store.invite(args.name, args.minutes, args.create, args.person)
            print("%s   (owner %s, %svalid %d minutes, one use)" % (
                made["code"], made["owner"], "the person's own login, " if made["person"] else "", made["minutes"]))
        elif args.cmd == "machines":
            if args.revoke:
                done = store.db.execute("DELETE FROM tokens WHERE owner=? AND label=?", (args.name, args.revoke)).rowcount
                store.db.commit()
                store.event(args.name, "revoke", args.revoke)
                print("revoked %d token(s) of %s" % (done, args.revoke))
            for row in store.db.execute("SELECT label, created, person FROM tokens WHERE owner=? ORDER BY created",
                                        (args.name,)):
                print("%-30s joined %s%s" % (row["label"], stamp(row["created"]),
                                             "  [the person's own login]" if row["person"] else ""))
        elif args.cmd == "sessions":
            for item in store.sessions(everything=True):
                print("%-7s %-34s %-18s %-6s last %s  %s%s" % (
                    "online" if item["online"] else "offline", item["label"], item["host"] or "",
                    item["state"] or "", stamp(item["last_seen"]), "[public] " if item["public"] else "", item["note"] or ""))
        elif args.cmd == "forget":
            for text in args.labels:
                owner_part, rest = text.split("/", 1)
                client_part, name_part = rest.split(":", 1)
                done = store.db.execute("DELETE FROM sessions WHERE owner=? AND client=? AND name=?",
                                        (owner_part, client_part, name_part)).rowcount
                store.db.commit()
                print("%s %s" % ("removed" if done else "no such session", text))
        elif args.cmd == "log":
            rows = store.db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (args.n,)).fetchall()
            for row in reversed(rows):
                item = store._message(row)
                print("#%d %s  %s -> %s  %s  %s" % (
                    item["id"], stamp(item["ts"]), item["from"], item["to"],
                    "read by " + row["read_by"] if row["read_by"] else "UNREAD",
                    item["body"].replace("\n", " ")[:80]))
    except Refused as err:
        print(err.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
