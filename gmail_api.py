"""Google OAuth and a narrow Gmail API adapter, scoped to one verified account."""

from email.utils import parseaddr
import json
import re
from secrets import token_urlsafe
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from yahoo_oauth import NoRedirect, OAuthError, YahooOAuth

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
MODIFY = "https://www.googleapis.com/auth/gmail.modify"
SETTINGS = "https://www.googleapis.com/auth/gmail.settings.basic"
SCOPES = frozenset({MODIFY, SETTINGS})
PROTECTED = frozenset({"UNREAD", "STARRED", "IMPORTANT"})
EXCLUDED = frozenset({"TRASH", "SPAM", "DRAFT"})


class GmailError(Exception):
    pass


def transport(request):
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        error.close()
        raise GmailError(f"Gmail API HTTP {error.code}") from None
    except (ValueError, OSError, URLError):
        raise GmailError("Gmail API response unavailable") from None


class GoogleOAuth(YahooOAuth):
    token_endpoint = "https://oauth2.googleapis.com/token"

    def __init__(self, address, *args, api_transport=transport, **kwargs):
        super().__init__(*args, **kwargs)
        self.address = address
        self.api_transport = api_transport

    def begin(self):
        state = token_urlsafe(32)
        return state, "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.callback, "response_type": "code",
            "scope": " ".join(sorted(SCOPES)), "state": state, "access_type": "offline",
            "prompt": "consent select_account", "login_hint": self.address,
        })

    def _request(self, form, previous=None):
        tokens = super()._request(form, previous)
        if not tokens.scopes or not SCOPES <= tokens.scopes:
            raise OAuthError("Google did not grant required Gmail scopes")
        if previous is None:
            Gmail(self.address, tokens.access, self.api_transport)
        return tokens


class Gmail:
    def __init__(self, address, access, send=transport):
        self._access = access
        self.send = send
        self.profile = self._request("/profile")
        if self.profile.get("emailAddress", "").casefold() != address.casefold():
            raise GmailError("Gmail grant belongs to a different account")

    def _request(self, path, *, params=None, body=None):
        url = BASE + path + ("?" + urlencode(params, doseq=True) if params else "")
        request = Request(url, json.dumps(body).encode() if body is not None else None,
                          {"Authorization": "Bearer " + self._access, "Content-Type": "application/json"})
        return self.send(request)

    def pages(self, path, key, params):
        seen = set()
        while True:
            result = self._request(path, params=params)
            yield from result.get(key, [])
            token = result.get("nextPageToken")
            if not token:
                return
            if token in seen:
                raise GmailError("Gmail returned a repeated page")
            seen.add(token)
            params = {**params, "pageToken": token}

    def search(self, query):
        return self.pages("/messages", "messages", {"q": query, "maxResults": 100})

    def metadata(self, message):
        return self._request("/messages/" + quote(message, safe=""), params={
            "format": "metadata", "metadataHeaders": ["From", "Subject"],
        })

    def labels(self):
        return {item["name"]: item["id"] for item in self._request("/labels").get("labels", [])
                if item["type"] == "user"}

    def ensure_label(self, name):
        label = self.labels().get(name)
        if label:
            return label
        try:
            self._request("/labels", body={"name": name})
        except GmailError:
            pass
        label = self.labels().get(name)
        if not label:
            raise GmailError("Gmail label creation could not be confirmed")
        return label

    def label_batch(self, messages, label):
        if label not in self.labels().values() or not 0 < len(messages) <= 1000:
            raise GmailError("Expected a bounded batch and an existing user label")
        before = {item: set(self.metadata(item)["labelIds"]) for item in messages}
        if any(flags & EXCLUDED for flags in before.values()):
            raise GmailError("Gmail batch contains an excluded message")
        try:
            self._request("/messages/batchModify", body={"ids": messages, "addLabelIds": [label]})
        except GmailError:
            pass
        for item, flags in before.items():
            after = set(self.metadata(item)["labelIds"])
            if label not in after or (flags ^ after) & (PROTECTED | {"INBOX"}):
                raise GmailError("Gmail batch could not be confirmed")

    def correct_category(self, message, old_label, new_label, category_labels):
        categories = set(category_labels) & set(self.labels().values())
        if old_label == new_label or not {old_label, new_label} <= categories:
            raise GmailError("Expected two different existing category labels")
        before = set(self.metadata(message)["labelIds"])
        if before & EXCLUDED:
            raise GmailError("Gmail correction targets an excluded message")
        if before & categories == {new_label}:
            return
        if before & categories != {old_label}:
            raise GmailError("Gmail correction conflicts with current labels")
        try:
            self._request("/messages/batchModify", body={
                "ids": [message], "addLabelIds": [new_label], "removeLabelIds": [old_label],
            })
        except GmailError:
            pass
        after = set(self.metadata(message)["labelIds"])
        if after & categories != {new_label} or (before ^ after) - {old_label, new_label}:
            raise GmailError("Gmail correction could not be confirmed")

    def filters(self):
        return self._request("/settings/filters").get("filter", [])

    def ensure_filter(self, sender, subject, label, *, permit_create=None):
        if label not in self.labels().values() or not sender.strip() or not subject.strip():
            raise GmailError("Expected a sender, subject and existing user label")
        criteria = {"from": sender, "subject": subject}
        action = {"addLabelIds": [label]}

        def verify():
            same = [item for item in self.filters() if item["criteria"] == criteria]
            if not same:
                return None
            if len(same) != 1 or same[0]["action"] != action:
                raise GmailError("Gmail filter conflicts with an existing rule")
            return same[0]

        existing = verify()
        if existing is not None:
            return existing
        if permit_create is not None and not permit_create():
            raise GmailError("Gmail filter create is pending independent confirmation")
        try:
            self._request("/settings/filters", body={"criteria": criteria, "action": action})
        except GmailError:
            pass
        confirmed = verify()
        if confirmed is None:
            raise GmailError("Gmail filter creation could not be confirmed")
        return confirmed

    def publish_reviewed_rule(self, sender, subject, label, category_labels, *, permit_create=None):
        """Publish a verified template and backfill every currently matched page."""
        if (not re.fullmatch(r"[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+", sender)
                or not subject.strip() or any(char in subject for char in ('"', chr(92), chr(13), chr(10)))):
            raise GmailError("Expected a literal sender and subject phrase")
        query = f'from:{sender} subject:"{subject}" -in:spam -in:trash -in:drafts'
        pending = []
        matched = 0
        for result in self.search(query):
            message = self.metadata(result["id"])
            values = {header["name"].casefold(): header["value"]
                      for header in message["payload"]["headers"]}
            flags = set(message["labelIds"])
            if flags & EXCLUDED:
                raise GmailError("Gmail rule search returned an excluded message")
            if (parseaddr(values.get("from", ""))[1].casefold() != sender.casefold()
                    or subject.casefold() not in values.get("subject", "").casefold()
                    or flags & (set(category_labels) - {label})):
                raise GmailError("Gmail history has a conflicting match")
            matched += 1
            if label not in flags:
                pending.append(result["id"])
        if not matched:
            raise GmailError("Gmail rule has no observed matching history")
        # Complete historical changes first so a rejected backfill never leaves
        # a newly enabled filter behind. Future runs deduplicate the filter.
        for start in range(0, len(pending), 100):
            self.label_batch(pending[start:start + 100], label)
        rule = self.ensure_filter(sender, subject, label, permit_create=permit_create)
        return {"filter_id": rule["id"], "matched": matched, "backfilled": len(pending)}
