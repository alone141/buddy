"""Buddies and groups in the shapes that the page draws. What they do is in ``buddy/groups.py``."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..store import Store
    from ..types import Buddy, Group, GroupMessage, Task

SHOWN_MESSAGES = 200
FIELDS = ("title", "folder", "members", "lead", "handover", "message_limit", "token_limit")


class People:
    def __init__(self, store: "Store") -> None:
        self.store = store

    def face(self, buddy_id: str | None) -> dict[str, Any] | None:
        """Name and colour from the user's own list, also of a Buddy that was deleted. No text of a model has a say in it."""
        buddy = self.store.groups.get_buddy(buddy_id) if buddy_id else None
        return None if buddy is None else {"id": buddy.id, "name": buddy.name, "colour": buddy.colour}

    def faces(self) -> list[dict[str, Any]]:
        return [{"id": buddy.id, "name": buddy.name, "colour": buddy.colour} for buddy in self.store.groups.list_buddies()]

    def of(self, task: "Task | None") -> dict[str, Any]:
        """Who works on a task, and in which group. Nothing for an ordinary one."""
        if task is None or task.buddy_id is None:
            return {}
        group = self.store.groups.get(task.group_id) if task.group_id else None
        return {"buddy": self.face(task.buddy_id), "group": {"id": group.id, "title": group.title} if group else None}

    # --- Buddies ------------------------------------------------------------

    def buddies(self) -> list[dict[str, Any]]:
        return [{"id": item.id, "name": item.name, "colour": item.colour, "job": item.job, "skills": item.skills, "can": item.can, "schedules": self.schedules(buddy_id=item.id), "version": item.version,
                 "groups": [self._without(group, item) for group in self.store.groups.groups_of(item.id)]}
                for item in self.store.groups.list_buddies()]

    @staticmethod
    def buddy_form(buddy: "Buddy") -> dict[str, Any]:
        """What the form for a Buddy holds. A form that was opened on another state than this one changes nothing."""
        return {"name": buddy.name, "job": buddy.job, "colour": buddy.colour, "can": list(buddy.can), "skills": list(buddy.skills)}

    @staticmethod
    def group_form(group: "Group") -> dict[str, Any]:
        return {"members": list(group.members), "lead": group.lead, "handover": group.handover, "message_limit": group.message_limit, "token_limit": group.token_limit}

    def schedules(self, buddy_id: str | None = None, group_id: str | None = None) -> list[str]:
        """The names of the schedules that a delete turns off."""
        return [item.title for item in [*self.store.list_schedules(), *self.store.triggers.list()] if item.enabled and (
            item.buddy_id == buddy_id if buddy_id else item.group_id == group_id)]

    def asked_by(self, task: "Task | None") -> list[str]:
        """The names of the Buddies on whose request a turn works. Empty when the user asked."""
        return self.store.groups.asked_by(task.id) if task is not None and task.group_id else []

    def _without(self, group: "Group", buddy: "Buddy") -> dict[str, Any]:
        """A group of a Buddy, and what becomes of it when that Buddy is deleted. The core does the same."""
        left = [item for item in group.members if item != buddy.id]
        lead = group.lead == buddy.id
        return {"id": group.id, "title": group.title, "lead": lead, "effect": "stops" if len(left) < 2 else "lead" if lead else "stays",
                "next_lead": (self.face(left[0]) or {}).get("name") if left and lead else None}

    # --- groups -------------------------------------------------------------

    @staticmethod
    def _state(group: Any, members: int) -> str:
        return "short" if members < 2 else group["state"] if isinstance(group, dict) else group.state

    def overview(self) -> list[dict[str, Any]]:
        return [{"id": item["id"], "title": item["title"], "state": self._state(item, len(item["members"])), "needs": item["cards"], "working": len(item["working"]),
                 "members": [face for one in item["members"] if (face := self.face(one))], "updated_at": item["updated_at"],
                 "last": item["last"] and {"from": item["last"]["name"] if item["last"]["sender"] == "buddy" else "", "schedule": item["last"]["sender"] == "schedule", "text": item["last"]["text"], "at": item["last"]["at"]}} for item in self.store.groups.overview()]

    def group(self, group: "Group", after: int, before: int) -> dict[str, Any]:
        """A group as it is now, with its newest messages, the ones after a number, or the ones before one."""
        now = self.store.groups.status(group.id)
        messages = (self.store.groups.messages(group.id, after=after, limit=SHOWN_MESSAGES) if after else
                    self.store.groups.messages(group.id, before=before or now["last_message"] + 1, limit=SHOWN_MESSAGES))
        members = [{**(self.face(item["buddy_id"]) or {"id": item["buddy_id"], "name": item["name"], "colour": "grey"}),
                    **{key: item[key] for key in ("lead", "state", "step", "waits_for", "task_id")}} for item in now["members"]]
        known = {item["id"] for item in members}
        others = {one for message in messages for one in (message.buddy_id, *message.to) if one and one not in known}
        why = now["why"]
        return {"group": {"id": group.id, "title": group.title, "state": self._state(group, len(members)), "workspace": group.folder, "members": members, "tokens": now["tokens"],
                          "limit": {"kind": why, "n": now["used"] if why == "messages" else now["tokens"]} if why else None,
                          "schedules": self.schedules(group_id=group.id), "version": group.version,
                          "handover": group.handover, "message_limit": group.message_limit, "token_limit": group.token_limit},
                "more": bool(after) and len(messages) == SHOWN_MESSAGES,
                "former": {one: face for one in others if (face := self.face(one))}, "messages": self._messages(messages)}

    def _messages(self, messages: list["GroupMessage"]) -> list[dict[str, Any]]:
        calls: dict[str, list[tuple[int, bool]]] = defaultdict(list)
        for task_id in {message.task_id for message in messages if message.task_id and message.from_seq is not None}:
            calls[task_id] = [(call.message_seq, call.state.value in ("error", "denied")) for call in self.store.calls(task_id)]
        shown = []
        for message in messages:
            steps = [bad for seq, bad in calls[message.task_id] if message.from_seq <= seq <= message.to_seq] if message.from_seq is not None and message.to_seq is not None else []
            shown.append({"n": message.n, "from": message.buddy_id if message.sender == "buddy" else message.sender, "name": message.name if message.sender == "schedule" else "", "event": message.event, "to": message.to, "text": message.text, "at": message.at, "kind": message.kind,
                          "steps": {"count": len(steps), "bad": sum(steps)},
                          "files": [{"id": f"g{message.n}-{index}", "name": item["name"], "size": item.get("size"), "picture": bool(item.get("picture"))}
                                    for index, item in enumerate(message.attachments)]})
        return shown

    def steps(self, group: "Group", number: int) -> tuple[str, list[Any]] | None:
        """The task behind a message, and the calls of the turn that ended with it."""
        message = next(iter(self.store.groups.messages(group.id, after=number - 1, limit=1)), None)
        if message is None or message.n != number or message.task_id is None or message.from_seq is None or message.to_seq is None:
            return None
        return message.task_id, [call for call in self.store.calls(message.task_id) if message.from_seq <= call.message_seq <= message.to_seq]

    def tasks(self, group: "Group") -> list["Task"]:
        """The lasting tasks of its members."""
        found = [self.store.get_task(item["task_id"]) for item in self.store.groups.status(group.id)["members"] if item["task_id"]]
        return [task for task in found if task is not None]

    def given(self, group: "Group") -> list[dict[str, Any]]:
        """The files that came with the user's messages to a group."""
        found, before = [], None
        while messages := self.store.groups.messages(group.id, before=before if before is not None else self.store.groups.status(group.id)["last_message"] + 1, limit=SHOWN_MESSAGES):
            found += [{"id": f"g{message.n}-{index}", "path": item["path"]} for message in messages for index, item in enumerate(message.attachments)]
            before = messages[0].n
            if before <= 1:
                break
        return found
