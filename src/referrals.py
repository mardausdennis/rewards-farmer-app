"""Read-only referral observation and private, account-bound local snapshots."""

from dataclasses import dataclass, field, replace
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import constants
from file_replace import read_file, replace_file
import run_record


TARGET = "https://rewards.bing.com/referandearn/"
# Aggregate remains false: observing one page cannot verify every field,
# language, nonzero value or populated friends list.
SELECTORS_VERIFIED = False
# Live proof on 2026-11-25 covers only the exact English P-label/P-number
# summary variant on one account's page. Other aliases remain synthetic-only;
# friends, status, populated rows and other page languages were not observed.
FIGURE_SELECTORS_VERIFIED = {"referrals": True, "friends": False, "pending_points": True,
	"earned_points": True, "referral_status": False}
UNREADABLE_CODES = frozenset(("signed_out", "challenge", "page_unknown", "link_missing", "link_ambiguous", "link_invalid", "read_failed", "storage_failed", "storage_unreadable", "not_read"))
REASON_CODES = frozenset(("location", "too_many_controls", "no_main", "not_complete", "no_copy_button", "copy_button_ambiguous", "input_ambiguous", "input_missing", "link_invalid", "invalid_snapshot", "read_failed"))
READY_TIMEOUT = 15.0
POLL_INTERVAL = 0.25


@dataclass(frozen=True)
class ReferralState:
	link: str | None = field(default=None, repr=False)
	link_found: bool = False
	referrals: int | None = None
	friends: int | None = None
	unreadable: str | None = None
	reason: str | None = None
	pending_points: int | None = None
	earned_points: int | None = None
	referral_status: str | None = None


def _allowed_page(value):
	try:
		p = urlsplit(value)
		return p.scheme == "https" and p.hostname == "rewards.bing.com" and p.path in ("/refer", "/refer/", "/referandearn", "/referandearn/") and not p.username and not p.password and p.port in (None, 443)
	except (TypeError, ValueError):
		return False


def _location_error(value):
	try:
		if urlsplit(value).hostname in ("login.live.com", "login.microsoftonline.com", "account.microsoft.com", "account.live.com"):
			return "signed_out"
	except (TypeError, ValueError):
		pass
	return "page_unknown"


def _link(value):
	if not isinstance(value, str) or not value or len(value) > 4096 or any(char.isspace() or ord(char) < 32 or 127 <= ord(char) < 160 for char in value):
		return None
	try:
		p = urlsplit(value)
		if p.scheme == "https" and p.hostname in ("rewards.bing.com", "www.bing.com", "bing.com") and not p.username and not p.password and p.port in (None, 443):
			return value
	except ValueError:
		pass
	return None


_PAGE_CHECK = r"""
const norm = value => String(value || '').replace(/\s+/g,' ').trim().toLowerCase();
const controls = document.querySelectorAll('h1,h2,h3,input[type="password"],button,a,[role="button"],iframe');
if (controls.length > 400) return {error:'page_unknown',reason:'too_many_controls'};
for (const n of controls) {
  const tag = n.tagName.toLowerCase();
  const label = norm(n.getAttribute('aria-label') || n.textContent);
  if (tag === 'input' && n.getAttribute('type') === 'password') return {error:'signed_out'};
  if (['sign in','sign up','join now','anmelden','sign in to microsoft rewards','sign in to your microsoft account','join microsoft rewards','sign up for microsoft rewards','log in'].includes(label)) return {error:'signed_out'};
  if (['verify you are human','verify your identity','security check','help us protect your account',"verify it's you"].includes(label)) return {error:'challenge'};
  if (tag === 'iframe' && /captcha|challenge|arkoselabs|verify/i.test((n.getAttribute('src') || '')+' '+(n.getAttribute('title') || ''))) return {error:'challenge'};
}
const root = document.querySelector('#main') || document.querySelector('main') || document.querySelector('[role="main"]');
if (!root) return {error:'page_unknown',reason:'no_main'};
if (document.readyState !== 'complete') return {error:'page_unknown',reason:'not_complete'};
const buttons = [...root.querySelectorAll('button,[role="button"]')].filter(n => ['copy link','link kopieren'].includes(norm(n.getAttribute('aria-label') || n.textContent)));
if (buttons.length !== 1) return {error:buttons.length ? 'link_ambiguous' : 'page_unknown',reason:buttons.length ? 'copy_button_ambiguous' : 'no_copy_button'};
"""
_READY = _PAGE_CHECK + "return {ready:true};"
_FIGURES_READY = _PAGE_CHECK + r"""
const visible=n=>!n.hidden && n.getAttribute('aria-hidden')!=='true' && (!n.closest || !n.closest('[aria-hidden="true"],[hidden]')) && (!n.getClientRects || n.getClientRects().length>0);
const headings=[...root.querySelectorAll('h2,h3,[role="heading"]')];
return {ready:['your referrals','your friends'].every(label=>headings.some(h=>visible(h)&&norm(h.textContent)===label))};
"""
_FIGURES = r"""
// Only exact label/value relationships are observations. Never return a
// person's row, count DOM entries or infer a zero from an empty section.
function referralFigures() {
  const output={}, seen={};
  const labels={referrals:['your referrals','referrals','referrals joined','total referrals'],friends:['your friends','friends','friends joined','friends who joined'],pending_points:['pending points','points pending','pending referral points'],earned_points:['earned points','points earned','earned referral points','referral points earned'],referral_status:['status','referral status']};
  const aliases=Object.entries(labels).flatMap(([code,words])=>words.map(word=>({code,word})));
  const visible=n=>!n.hidden && n.getAttribute('aria-hidden')!=='true' && (!n.closest || !n.closest('[aria-hidden="true"],[hidden]')) && (!n.getClientRects || n.getClientRects().length>0);
  const nodes=[...root.querySelectorAll('h2,h3,p,span,div,dt,dd,[aria-label]')];
  const diag=typeof diagnostic==='object'?diagnostic:null;
  if(diag) diag.node_limit_exceeded=nodes.length>1600;
  if(nodes.length>1600) return {};
  const headings=[...root.querySelectorAll('h2,h3,[role="heading"]')];
  const sectionNames=['your referrals','your friends'];
  const referralSummary=sectionNames.every(label=>headings.some(h=>visible(h)&&norm(h.textContent)===label));
  const inArea=n=>headings.some(h=>{
    if(!visible(h)||!sectionNames.includes(norm(h.textContent))) return false;
    // A section/article with exactly one heading cannot silently widen past
    // a later unrelated section that happens to share the same container.
    const parent=h.parentElement;
    if(parent && ['SECTION','ARTICLE'].includes(parent.tagName) && parent.querySelectorAll('h1,h2,h3,[role="heading"]').length===1 && parent.contains(n)) return true;
    for(let next=h.nextElementSibling;next;next=next.nextElementSibling){
      if(/^H[12]$/.test(next.tagName)||next.getAttribute('role')==='heading') break;
      if(next===n || next.contains(n)) return true;
    }
    return false;
  });
  const numeric=text=>{
    if(!/^(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)$/.test(text)) return null;
    const value=Number(text.replace(/,/g,''));
    return Number.isSafeInteger(value)&&value<=2147483647?value:null;
  };
  function capture(code,text){
    const value=code==='referral_status'?({pending:'pending',completed:'completed',mixed:'mixed'}[norm(text)]??null):numeric(text.trim());
    if(value===null) return;
    (seen[code]??=new Set()).add(value);
  }
  // Observe exclusion branches separately. These flags never admit a value
  // into output, and hidden labels remain rejected by the original loop.
  if(diag) try{
    diag.headings=Object.fromEntries(sectionNames.map((label,index)=>{
      const matched=headings.filter(h=>norm(h.textContent)===label);
      return [index?'friends':'referrals',{present:matched.length>0,visible:matched.some(visible)}];
    }));
    diag.summary=Object.fromEntries(['referrals','earned_points','pending_points'].map(code=>[code,{present:false,visible:false,next_p_visible:false,numeric:false}]));
    diag.rejected={visibility:0,area:0,parse:0};
    for(const node of nodes){
      const aria=node.getAttribute('aria-label');
      const text=String(aria||node.textContent||'').replace(/\s+/g,' ').trim();
      if(text.length>128) continue;
      const normalized=norm(text),next=node.nextElementSibling;
      const summaryCode=({referrals:'referrals','earned points':'earned_points','pending points':'pending_points'})[normalized];
      if(summaryCode&&node.tagName==='P'){
        const flags=diag.summary[summaryCode],nextVisible=Boolean(next&&next.tagName==='P'&&visible(next));
        flags.present=true;
        flags.visible ||= visible(node);
        flags.next_p_visible ||= nextVisible;
        flags.numeric ||= nextVisible&&numeric(String(next.textContent||'').replace(/\s+/g,' ').trim())!==null;
      }
      const matched=aliases.filter(({word})=>normalized===word||new RegExp('^'+word+'\\s*:?\\s+(.+)$').test(normalized));
      if(!matched.length) continue;
      if(!visible(node)){diag.rejected.visibility++;continue;}
      const summary=referralSummary&&summaryCode&&node.tagName==='P';
      const eligible=matched.filter(({word})=>inArea(node)||(aria&&(word.includes('referral')||word.includes('joined'))));
      if(!summary&&!eligible.length){
        diag.rejected.area++;continue;
      }
      const candidates=summary?[{code:summaryCode,word:normalized}]:eligible;
      let hidden=false;
      const parsed=candidates.some(({code,word})=>{
        let candidate;
        if(summary||normalized===word){
          if(next&&!visible(next)){hidden=true;return false;}
          if(!next||(summary?next.tagName!=='P':/^H[1-6]$/.test(next.tagName))) return false;
          candidate=String(next.textContent||'').replace(/\s+/g,' ').trim();
        }else candidate=normalized.match(new RegExp('^'+word+'\\s*:?\\s+(.+)$'))[1];
        return code==='referral_status'?['pending','completed','mixed'].includes(norm(candidate)):numeric(candidate)!==null;
      });
      if(!parsed) diag.rejected[hidden?'visibility':'parse']++;
    }
  }catch(_){
    diag.headings=diag.summary=diag.rejected=null;
    diag.capture_failed=true;
  }
  for(const node of nodes){
    if(!visible(node)) continue;
    // textContent never leaves this execution and is not a diagnostic field.
    const aria=node.getAttribute('aria-label');
    const text=String(aria||node.textContent||'').replace(/\s+/g,' ').trim();
    if(text.length>128) continue;
    // Phase B observed exact P label -> P number pairs on the recognized
    // English referral page, outside the friends list itself. This is not a
    // generic points scraper: require both page headings and exact labels.
    const summaryCode=({referrals:'referrals','earned points':'earned_points','pending points':'pending_points'})[norm(text)];
    if(referralSummary&&summaryCode&&node.tagName==='P'){
      const next=node.nextElementSibling;
      if(next&&next.tagName==='P'&&visible(next)) capture(summaryCode,String(next.textContent||'').replace(/\s+/g,' ').trim());
      continue;
    }
    for(const {code,word} of aliases){
      const normalized=norm(text);
      const explicit=word.includes('referral')||word.includes('joined');
      if(!inArea(node)&&!(aria&&explicit)) continue;
      if(normalized===word){
        const next=node.nextElementSibling;
        if(next&&visible(next)&&!/^H[1-6]$/.test(next.tagName)) capture(code,String(next.textContent||'').replace(/\s+/g,' ').trim());
      }else{
        const match=normalized.match(new RegExp('^'+word+'\\s*:?\\s+(.+)$'));
        if(match) capture(code,match[1]);
      }
    }
  }
  for(const [code,values] of Object.entries(seen)) if(values.size===1) output[code]=[...values][0];
  return output;
}
const figures=referralFigures();
"""
_SNAPSHOT = r"""
const diagnostic={root_found:Boolean(document.querySelector('#main')||document.querySelector('main')||document.querySelector('[role="main"]')),node_limit_exceeded:null,capture_failed:false};
const snapshot=(()=>{
""" + _PAGE_CHECK + _FIGURES + r"""
const [copy] = buttons;
let parent = copy.parentElement;
for (let depth=0; parent && depth<6 && root.contains(parent); depth++, parent=parent.parentElement) {
  const inputs = parent.querySelectorAll('input[type="text"],input[type="url"],input:not([type])');
  if (inputs.length > 1) return {error:'link_ambiguous',reason:'input_ambiguous'};
  if (inputs.length === 1) {
    for (const input of inputs) return {link:String(input.value || '').trim(),figures};
  }
  if (parent === root) break;
}
return {error:'link_missing',reason:'input_missing',figures};
})();
return {...snapshot,diagnostic};
"""


@contextmanager
def _private_transport():
	# WebDriver and HTTP debug responses include returned input values.
	loggers = [logging.getLogger(name) for name in ("selenium.webdriver.remote.remote_connection", "urllib3.connectionpool")]
	previous = [logger.disabled for logger in loggers]
	try:
		for logger in loggers:
			logger.disabled = True
		yield
	finally:
		for logger, disabled in zip(loggers, previous):
			logger.disabled = disabled


def read_referral_page(driver) -> ReferralState:
	"""One navigation, no clicks; figures require explicit labels, not row counts."""
	diagnostic = {"location_class": "unavailable"}
	state = ReferralState(unreadable="read_failed", reason="read_failed")
	try:
		with _private_transport():
			state = _read_page(driver, diagnostic)
		return state
	finally:
		# Keep the normal reader result even if diagnostic persistence fails.
		try:
			run_record.emit("referral_figures_diagnostic", **_diagnostic_record(diagnostic, state))
		except Exception:
			pass


def _diagnostic_record(observed, state):
	"""Project an untrusted driver packet to fixed codes, booleans and counts."""
	def count(value, maximum):
		return value if type(value) is int and 0 <= value <= maximum else None
	def flags(raw, codes, names):
		raw = raw if isinstance(raw, dict) else {}
		return {code: {name: row.get(name) if type(row.get(name)) is bool else None for name in names}
			for code in codes for row in [raw.get(code) if isinstance(raw.get(code), dict) else {}]}
	raw = observed.get("snapshot")
	raw = raw if isinstance(raw, dict) else {}
	rejected = raw.get("rejected") if isinstance(raw.get("rejected"), dict) else {}
	figures = _figures({key: getattr(state, key, None) for key in FIGURE_FIELDS}) if state.unreadable in (None, "link_missing") else {}
	return {"copy_ready_ms": count(observed.get("copy_ready_ms"), 2147483647),
		"snapshot_ms": count(observed.get("snapshot_ms"), 2147483647),
		"figures_wait_ms": count(observed.get("figures_wait_ms"), 2147483647),
		"figures_block_seen": observed.get("figures_block_seen") is True,
		"root_found": raw.get("root_found") if type(raw.get("root_found")) is bool else observed.get("root_found") if type(observed.get("root_found")) is bool else None,
		"location_class": observed.get("location_class") if observed.get("location_class") in ("referral", "signed_out", "other", "unavailable") else "unavailable",
		"node_limit_exceeded": raw.get("node_limit_exceeded") if type(raw.get("node_limit_exceeded")) is bool else None,
		"capture_failed": raw.get("capture_failed") if type(raw.get("capture_failed")) is bool else None,
		"headings": flags(raw.get("headings"), ("referrals", "friends"), ("present", "visible")),
		"summary": flags(raw.get("summary"), ("referrals", "earned_points", "pending_points"), ("present", "visible", "next_p_visible", "numeric")),
		"rejected": {name: count(rejected.get(name), 1600) for name in ("visibility", "area", "parse")},
		"figures_state": "read" if figures else "unknown"}


@contextmanager
def _command_timeout(driver, seconds):
	# Bound HTTP commands as well as the readiness loop. Disable retries so a
	# transport timeout cannot multiply the budget; restore the caller's setup.
	connection = getattr(driver, "command_executor", None)
	config = getattr(connection, "_client_config", None)
	if config is None:
		yield
		return
	from urllib3.util import Timeout
	previous = config.timeout
	pool = getattr(connection, "_conn", None)
	request = getattr(pool, "request", None)
	def bounded_request(*args, **kwargs):
		kwargs["retries"] = False
		return request(*args, **kwargs)
	try:
		config.timeout = Timeout(total=seconds, connect=min(2, seconds), read=seconds)
		if callable(request): pool.request = bounded_request
		yield
	finally:
		config.timeout = previous
		if callable(request): pool.request = request


def _page_failure(raw):
	if not isinstance(raw, dict):
		return ReferralState(unreadable="page_unknown", reason="invalid_snapshot")
	code, reason = raw.get("error"), raw.get("reason")
	return ReferralState(unreadable=code if isinstance(code, str) and code in UNREADABLE_CODES else "page_unknown",
		reason=reason if isinstance(reason, str) and reason in REASON_CODES else None)


def _wait_ready(driver, diagnostic, deadline):
	failure = ReferralState(unreadable="page_unknown", reason="not_complete")
	# At most 61 probes including the initial one; no unbounded fake-clock loop.
	for attempt in range(int(READY_TIMEOUT / POLL_INTERVAL) + 1):
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			return failure
		with _command_timeout(driver, min(2, remaining)):
			raw = driver.execute_script(_READY)
		if isinstance(raw, dict) and raw.get("ready") is True and not raw.get("error"):
			at = time.monotonic()
			diagnostic["root_found"] = True
			if at <= deadline:
				diagnostic["copy_ready_ms"] = max(0, round((at - diagnostic["started"]) * 1000))
				return None
			return failure
		failure = _page_failure(raw)
		if failure.reason in ("no_main", "not_complete", "no_copy_button", "copy_button_ambiguous"):
			diagnostic["root_found"] = failure.reason != "no_main"
		if failure.unreadable in ("signed_out", "challenge") or failure.reason in ("too_many_controls", "invalid_snapshot"):
			return failure
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			return failure
		time.sleep(min(POLL_INTERVAL, remaining))
	return failure


def _wait_figures(driver, diagnostic, deadline):
	"""Share copy readiness's deadline; a missing summary never loses the link."""
	began = time.monotonic()
	diagnostic["figures_block_seen"] = False
	try:
		for _ in range(int(READY_TIMEOUT / POLL_INTERVAL) + 1):
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				return None
			with _command_timeout(driver, min(2, remaining)):
				location = driver.current_url
				if not _allowed_page(location):
					diagnostic["location_class"] = "signed_out" if _location_error(location) == "signed_out" else "other"
					return ReferralState(unreadable=_location_error(location), reason="location")
				remaining = deadline - time.monotonic()
				if remaining <= 0:
					return None
				with _command_timeout(driver, min(2, remaining)):
					raw = driver.execute_script(_FIGURES_READY)
			if isinstance(raw, dict) and raw.get("ready") is True and not raw.get("error"):
				diagnostic["figures_block_seen"] = time.monotonic() <= deadline
				return None
			failure = _page_failure(raw)
			if failure.unreadable in ("signed_out", "challenge"):
				return failure
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				return None
			time.sleep(min(POLL_INTERVAL, remaining))
		return None
	except Exception:
		# This extra readiness observation cannot invalidate an otherwise usable
		# link. The final snapshot still performs the original page/gate checks.
		return None
	finally:
		diagnostic["figures_wait_ms"] = max(0, round((time.monotonic() - began) * 1000))


def _read_page(driver, diagnostic):
	try:
		with _command_timeout(driver, 65):
			diagnostic["started"] = time.monotonic()
			driver.get(TARGET)
		with _command_timeout(driver, 2):
			location = driver.current_url
		diagnostic["location_class"] = "referral" if _allowed_page(location) else "signed_out" if _location_error(location) == "signed_out" else "other"
		if not _allowed_page(location):
			return ReferralState(unreadable=_location_error(location), reason="location")
		deadline = time.monotonic() + READY_TIMEOUT
		failure = _wait_ready(driver, diagnostic, deadline)
		if failure is not None:
			return failure
		failure = _wait_figures(driver, diagnostic, deadline)
		if failure is not None:
			return failure
		with _command_timeout(driver, 8):
			raw = driver.execute_script(_SNAPSHOT)
		diagnostic["snapshot_ms"] = max(0, round((time.monotonic() - diagnostic["started"]) * 1000))
		diagnostic["snapshot"] = raw.get("diagnostic") if isinstance(raw, dict) else None
		with _command_timeout(driver, 2):
			location = driver.current_url
		diagnostic["location_class"] = "referral" if _allowed_page(location) else "signed_out" if _location_error(location) == "signed_out" else "other"
		if not _allowed_page(location):
			return ReferralState(unreadable=_location_error(location), reason="location")
		if not isinstance(raw, dict):
			return _page_failure(raw)
		if raw.get("error"):
			state = _page_failure(raw)
			return replace(state, **_figures(raw.get("figures"))) if state.unreadable == "link_missing" else state
		value = raw.get("link")
		link = _link(value)
		if link is None:
			return ReferralState(unreadable="link_missing" if not value else "link_invalid", reason="input_missing" if not value else "link_invalid",
				**(_figures(raw.get("figures")) if not value else {}))
		return ReferralState(link=link, link_found=True, **_figures(raw.get("figures")))
	except Exception:
		# WebDriver messages can contain the full private URL or returned markup.
		return ReferralState(unreadable="read_failed", reason="read_failed")


def _home(directory=None):
	return Path(directory if directory is not None else os.environ.get("REWARDS_FARMER_DATA_HOME") or constants.DATA_HOME)


def _stored(directory):
	try:
		value = json.loads(read_file(_home(directory) / "referral.json"))
	except FileNotFoundError:
		return {"v": 1, "accounts": {}}
	if not isinstance(value, dict) or value.get("v") != 1 or not isinstance(value.get("accounts"), dict):
		raise ValueError("storage_unreadable")
	return value


def save_referral_state(account, state, *, read_at, run_id, directory=None):
	value = _stored(directory)
	previous = _snapshot(value["accounts"].get(account))
	if _time(read_at) is None:
		raise ValueError("storage_unreadable")
	link = _link(state.link) if state.link_found is True and state.unreadable is None else None
	unreadable = _unreadable(state.unreadable) if state.unreadable is not None else None if link else "link_invalid" if state.link else "link_missing"
	observed = _figures({key: getattr(state, key, None) for key in FIGURE_FIELDS}) if state.unreadable in (None, "link_missing") else {}
	good_figures = bool(observed)
	retained = _figures(previous) if _time(previous.get("figures_read_at")) is not None else {}
	value["accounts"][account] = {"link": link or previous.get("link"), "link_found": bool(link or previous.get("link")),
		"link_read_at": read_at if link else previous.get("link_read_at"), "last_attempt_at": read_at,
		**{key: (observed if good_figures else retained).get(key) for key in FIGURE_FIELDS},
		"figures_read_at": read_at if good_figures else previous.get("figures_read_at") if retained else None,
		"figures_state": "read" if good_figures else "stale" if retained else "unknown", "unreadable": unreadable, "run_id": run_id}
	path = _home(directory) / "referral.json"
	path.parent.mkdir(parents=True, exist_ok=True)
	name = None
	try:
		with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, prefix=".referral-", delete=False) as stream:
			name = stream.name
			json.dump(value, stream, ensure_ascii=False)
			stream.write("\n")
			stream.flush()
			os.fsync(stream.fileno())
		replace_file(name, path)
	finally:
		if name is not None:
			Path(name).unlink(missing_ok=True)


def _time(value):
	try:
		parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
		return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
	except (ValueError, TypeError, AttributeError):
		return None


def _unreadable(value):
	return value if isinstance(value, str) and value in UNREADABLE_CODES else "storage_unreadable" if value is not None else None


FIGURE_FIELDS = ("referrals", "friends", "pending_points", "earned_points", "referral_status")


def _figures(raw):
	if not isinstance(raw, dict): return {}
	result = {key: raw[key] for key in FIGURE_FIELDS[:-1] if type(raw.get(key)) is int and 0 <= raw[key] <= 2147483647}
	if isinstance(raw.get("referral_status"), str) and raw["referral_status"] in ("pending", "completed", "mixed"):
		result["referral_status"] = raw["referral_status"]
	return result


def _snapshot(value):
	if value is None:
		return {}
	if not isinstance(value, dict) or _time(value.get("last_attempt_at", value.get("read_at"))) is None:
		raise ValueError("storage_unreadable")
	stamp = value.get("last_attempt_at", value.get("read_at"))
	link = _link(value.get("link")) if value.get("link_found") is True else None
	# Older snapshots only verified their link when that single read succeeded.
	link_at = value.get("link_read_at") if "link_read_at" in value else value.get("read_at") if value.get("unreadable") is None else None
	if _time(link_at) is None or _time(link_at) > _time(stamp):
		link, link_at = None, None
	return {**value, "link": link, "link_read_at": link_at if link else None, "last_attempt_at": stamp}


def get_referral_info(account, *, directory=None):
	result = {"link": None, "link_found": False, **{key: None for key in FIGURE_FIELDS},
		"figures_read_at": None, "figures_state": "unknown", "read_at": None, "unreadable": "not_read"}
	if account is None:
		return result
	try:
		stored = _snapshot(_stored(directory)["accounts"].get(account))
	except (OSError, ValueError):
		stored = {}
		result["unreadable"] = "storage_unreadable"
	latest = None
	for identity in run_record.list_run_ids(str(_home(directory) / "runs")):
		for event in run_record.read_events(str(_home(directory) / "runs" / (identity + ".jsonl"))):
			if event.get("type") != "referral_state" or event.get("account_id", "@root" if event.get("account") == "default" else event.get("account")) != account or event.get("v", 1) != 1:
				continue
			stamp = _time(event.get("read_at") or event.get("ts"))
			if stamp is not None and (latest is None or stamp >= latest[0]):
				latest = stamp, event
	data = stored
	matched = True
	if latest is not None and (not stored or latest[0] >= _time(stored["last_attempt_at"])):
		event = latest[1]
		matched = bool(stored) and stored.get("run_id") == event.get("run") and _time(stored["last_attempt_at"]) == latest[0]
		data = {**event, "last_attempt_at": event.get("read_at") or event.get("ts")}
	if not data:
		return result
	# The link is an independently dated good observation, not a field of the
	# latest event. A later failed attempt must not invalidate that observation.
	result.update(link=stored.get("link"), link_found=bool(stored.get("link")),
		read_at=stored.get("link_read_at") if stored.get("link") else data.get("last_attempt_at"), unreadable=_unreadable(data.get("unreadable")))
	figures = _figures(stored)
	figure_time = _time(stored.get("figures_read_at"))
	if figures and figure_time is not None and figure_time <= _time(stored["last_attempt_at"]):
		fresh = stored.get("figures_state") == "read" and figure_time == _time(stored["last_attempt_at"]) and matched
		result.update(figures, figures_read_at=stored["figures_read_at"], figures_state="read" if fresh else "stale")
	if data.get("link_found") is True and (not matched or result["link"] is None) and result["unreadable"] is None:
		result["unreadable"] = "storage_unreadable"
	return result
