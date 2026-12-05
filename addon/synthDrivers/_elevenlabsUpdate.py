# -*- coding: utf-8 -*-
# Looks for a newer version of the add-on among its releases on GitHub, and
# installs it if the user wants it.
#
# The leading underscore keeps NVDA from listing this module as a synthesizer.

import ctypes
import importlib
import json
import os
import re
import shutil
import socket
import ssl
import tempfile
import threading
from ctypes import wintypes
from urllib import request as urlrequest
from urllib.error import URLError
from urllib.parse import urlsplit

import addonHandler
import globalVars
import gui
import queueHandler
import ui
import wx
from addonHandler import addonVersionCheck
from logHandler import log

try:
	# Installs _ for the add-on's own translations in locale.
	addonHandler.initTranslation()
except Exception:
	log.debugWarning("ElevenLabs: translations unavailable", exc_info=True)

# MessageDialog was added in NVDA 2025.1; older versions use gui.messageBox.
try:
	from gui.message import DefaultButton, DialogType, MessageDialog, ReturnCode
except ImportError:
	MessageDialog = None

RELEASE_URL = "https://api.github.com/repos/Sightless-Soundworks/ElevenLabsTTS-NVDA/releases/latest"
CHECK_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 60
# Seconds after NVDA starts before the check, so it doesn't hold start up back.
STARTUP_DELAY = 10
# Translators: title of the messages about updating the add-on.
UPDATE_TITLE = _("ElevenLabs TTS update")

# Held from a check until the update is installed or turned down, so they can't overlap.
_busy = threading.Lock()


def checkAtStartup():
	"""Checks for an update once NVDA has started, unless add-ons can't be installed."""
	if globalVars.appArgs.secure or getattr(globalVars.appArgs, "launcher", False):
		return
	timer = threading.Timer(STARTUP_DELAY, _startCheck, args=(False,))
	timer.daemon = True
	timer.start()


def check():
	"""Checks for an update because the user asked, telling them too when there is none."""
	if not _startCheck(True):
		# Translators: spoken when a check is asked for during another one.
		ui.message(_("A check is already running"))
		return
	# Translators: spoken when the user starts a check for a new version of the add-on.
	ui.message(_("Checking for updates"))


def _startCheck(manual):
	"""Checks in the background; False if a check or update is already running."""
	if not _busy.acquire(blocking=False):
		return False
	threading.Thread(target=_check, args=(manual,), name="ElevenLabsUpdateCheck", daemon=True).start()
	return True


def _check(manual):
	addon = addonHandler.getCodeAddon()
	current = addon.manifest["version"]
	try:
		release = _latestRelease(addon.name)
	except Exception:
		_busy.release()
		if not manual:
			# Often just offline, and the user didn't ask.
			log.debugWarning("ElevenLabs: could not check for updates", exc_info=True)
			return
		log.error("ElevenLabs: could not check for updates", exc_info=True)
		# Translators: spoken when the check for a new version of the add-on fails.
		_speak(_("Could not check for updates. See the NVDA log for details."))
		return
	if release is None or _versionKey(release[0]) <= _versionKey(current):
		_busy.release()
		log.debug(f"ElevenLabs: no update; {current} is installed, {release[0] if release else 'none'} released.")
		if manual:
			# Translators: spoken when the check finds no newer version of the add-on.
			_speak(_("You have the newest version of ElevenLabs TTS."))
		return
	wx.CallAfter(_offer, addon.name, release[0], release[1], current, manual)


def _latestRelease(name):
	"""(version, download URL) of the add-on in the latest release; None if it has none."""
	with _open(RELEASE_URL, CHECK_TIMEOUT, {"Accept": "application/vnd.github+json"}) as response:
		data = json.loads(response.read().decode("utf-8"))
	pattern = re.compile(rf"{re.escape(name)}-(\d[\w.-]*)\.nvda-addon", re.IGNORECASE)
	for asset in data.get("assets") or ():
		match = pattern.fullmatch(asset.get("name") or "")
		if match and asset.get("browser_download_url"):
			return match.group(1), asset["browser_download_url"]
	return None


def _formatVersion(version):
	return ".".join(str(number) for number in version)


def _versionKey(version):
	"""Compares versions by their numbers, e.g. 2.10 after 2.9."""
	return tuple(int(number) for number in re.findall(r"\d+", version))


def _offer(name, version, url, current, manual):
	"""Asks whether to update, and downloads the update if so. On the main thread."""
	if _isInstalled(name, version):
		# Installed already, and waiting for NVDA to restart.
		_busy.release()
		if manual:
			_promptRestart()
		return
	if not _ask(
		# Translators: asked when a newer version of the add-on is available,
		# e.g. "Version 2.3 of ElevenLabs TTS is available. You have version 2.2.1. ..."
		_(
			"Version {version} of ElevenLabs TTS is available. You have version {current}. "
			"Do you want to update now?"
		).format(version=version, current=current)
	):
		_busy.release()
		return
	# Translators: spoken while the new version of the add-on is downloaded.
	ui.message(_("Downloading the update"))
	threading.Thread(
		target=_download, args=(name, version, url), name="ElevenLabsUpdateDownload", daemon=True
	).start()


def _isInstalled(name, version):
	"""Whether this version or a newer one is installed and waiting for NVDA to restart."""
	return any(
		addon.isPendingInstall and addon.name.lower() == name.lower()
		and _versionKey(addon.manifest["version"]) >= _versionKey(version)
		for addon in addonHandler.getAvailableAddons()
	)


def _download(name, version, url):
	handle, path = tempfile.mkstemp(prefix=f"{name}-{version}-", suffix=".nvda-addon")
	os.close(handle)
	try:
		with _open(url, DOWNLOAD_TIMEOUT) as response, open(path, "wb") as file:
			shutil.copyfileobj(response, file)
	except Exception:
		log.error(f"ElevenLabs: could not download {url}", exc_info=True)
		_remove(path)
		_busy.release()
		# Translators: shown when the new version of the add-on can't be downloaded.
		wx.CallAfter(_showError, _("The update could not be downloaded. See the NVDA log for details."))
		return
	wx.CallAfter(_install, version, path)


def _install(version, path):
	"""Installs the downloaded add-on, deletes the file and offers to restart NVDA. On the main thread."""
	try:
		bundle = addonHandler.AddonBundle(path)
		if not addonVersionCheck.isAddonCompatible(bundle):
			log.warning(
				f"ElevenLabs: version {version} needs at least NVDA {_formatVersion(bundle.minimumNVDAVersion)} "
				f"and was tested up to {_formatVersion(bundle.lastTestedNVDAVersion)}, so it isn't installed."
			)
			_showError(
				# Translators: shown when the new version of the add-on needs another version of NVDA.
				_("Version {version} of ElevenLabs TTS can't be used with this version of NVDA.").format(
					version=version
				)
			)
			return
		_installBundle(path, bundle)
	except Exception:
		log.error(f"ElevenLabs: could not install {path}", exc_info=True)
		# Translators: shown when the new version of the add-on can't be installed.
		_showError(_("The update could not be installed. See the NVDA log for details."))
		return
	finally:
		_remove(path)
		_busy.release()
	log.info(f"ElevenLabs: version {version} is installed and used once NVDA restarts.")
	_promptRestart()


def _promptRestart():
	# Not imported with gui in every NVDA version.
	from gui import addonGui

	addonGui.promptUserForRestart()


def _installBundle(path, bundle):
	"""Installs bundle in place of the running version, as the add-on store does, but
	without its questions. Raises if that fails."""
	# Renamed from _addonStore in NVDA 2025.1.
	for moduleName in ("addonStore.install", "_addonStore.install"):
		try:
			store = importlib.import_module(moduleName)
		except ImportError:
			continue
		store.installAddon(path)
		return
	# NVDA 2023.1 has no add-on store, so this is what its add-ons manager does.
	previous = next(
		(
			addon for addon in addonHandler.getAvailableAddons()
			if not addon.isPendingRemove and addon.name.lower() == bundle.name.lower()
		),
		None,
	)
	addonHandler.installAddonBundle(bundle)
	if previous is not None:
		previous.requestRemove()


def _remove(path):
	try:
		os.remove(path)
	except OSError:
		log.debugWarning(f"ElevenLabs: could not delete {path}", exc_info=True)


def _speak(text):
	"""ui.message from any thread."""
	queueHandler.queueFunction(queueHandler.eventQueue, ui.message, text)


def _showModal(dialog):
	# Without a parent, NVDA's main frame has to make room for it, as gui.messageBox does.
	gui.mainFrame.prePopup()
	try:
		return dialog.ShowModal()
	finally:
		gui.mainFrame.postPopup()


def _ask(message):
	"""True if the user answers yes to message."""
	if MessageDialog is not None:
		dialog = MessageDialog(
			None, message, UPDATE_TITLE, dialogType=DialogType.STANDARD,
			buttons=(DefaultButton.YES, DefaultButton.NO),
		)
		return _showModal(dialog) == ReturnCode.YES
	return gui.messageBox(message, UPDATE_TITLE, wx.YES_NO | wx.ICON_QUESTION) == wx.YES


def _showError(message):
	if MessageDialog is not None:
		_showModal(MessageDialog(
			None, message, UPDATE_TITLE, dialogType=DialogType.ERROR, buttons=(DefaultButton.OK,),
		))
	else:
		gui.messageBox(message, UPDATE_TITLE, wx.OK | wx.ICON_ERROR)


class _RedirectTracker(urlrequest.HTTPRedirectHandler):
	"""Remembers the host redirected to last, as a download goes on to another host."""

	def __init__(self):
		super().__init__()
		self.host = None

	def redirect_request(self, req, fp, code, msg, headers, newurl):
		self.host = urlsplit(newurl).hostname
		return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, timeout, headers=None):
	"""Opens url. If Windows doesn't trust the server's certificate, it is asked to fetch
	the root certificate, as NVDA does for its own updates, and url is tried once more."""
	headers = dict(headers or {})
	# GitHub refuses requests without one.
	headers.setdefault("User-Agent", "ElevenLabsTTS-NVDA")
	for attempt in range(2):
		redirects = _RedirectTracker()
		try:
			opener = urlrequest.build_opener(redirects)
			return opener.open(urlrequest.Request(url, headers=headers), timeout=timeout)
		except URLError as e:
			if attempt or not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
				raise
			host = redirects.host or urlsplit(url).hostname
		log.debug(f"ElevenLabs: {host}'s certificate isn't trusted; updating Windows' root certificates.")
		_updateRootCertificates(host, timeout)


class _CertUsageMatch(ctypes.Structure):
	_fields_ = (
		("dwType", wintypes.DWORD),
		("cUsageIdentifier", wintypes.DWORD),
		("rgpszUsageIdentifier", ctypes.c_void_p),
	)


class _CertChainPara(ctypes.Structure):
	_fields_ = (("cbSize", wintypes.DWORD), ("RequestedUsage", _CertUsageMatch))


# Own handle, so the argtypes set here can't clash with ctypes.windll users.
_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_crypt32.CertCreateCertificateContext.argtypes = (wintypes.DWORD, ctypes.c_char_p, wintypes.DWORD)
_crypt32.CertCreateCertificateContext.restype = ctypes.c_void_p
_crypt32.CertGetCertificateChain.argtypes = (
	ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
	ctypes.POINTER(_CertChainPara), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
)
_crypt32.CertGetCertificateChain.restype = wintypes.BOOL
_crypt32.CertFreeCertificateChain.argtypes = (ctypes.c_void_p,)
_crypt32.CertFreeCertificateChain.restype = None
_crypt32.CertFreeCertificateContext.argtypes = (ctypes.c_void_p,)
_crypt32.CertFreeCertificateContext.restype = wintypes.BOOL
_X509_ASN_ENCODING = 0x1


def _updateRootCertificates(host, timeout):
	"""Has Windows check host's certificate, which makes it fetch a missing root certificate.
	Older Windows, such as Windows 7, lack the roots of many servers until then."""
	context = ssl._create_unverified_context()
	with socket.create_connection((host, 443), timeout=timeout) as sock:
		with context.wrap_socket(sock, server_hostname=host) as tls:
			cert = tls.getpeercert(True)
	certContext = _crypt32.CertCreateCertificateContext(_X509_ASN_ENCODING, cert, len(cert))
	if not certContext:
		raise ctypes.WinError(ctypes.get_last_error())
	try:
		chain = ctypes.c_void_p()
		para = _CertChainPara(cbSize=ctypes.sizeof(_CertChainPara))
		if _crypt32.CertGetCertificateChain(
			None, certContext, None, None, ctypes.byref(para), 0, None, ctypes.byref(chain),
		):
			_crypt32.CertFreeCertificateChain(chain)
	finally:
		_crypt32.CertFreeCertificateContext(certContext)
