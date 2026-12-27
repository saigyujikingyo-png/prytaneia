"""Trusted personnel changes, on the same transaction and ACLs as Office Git.

A plan replaces the named employees' memberships. Project records, teams and
document rights still live in the original tables. No action here signs in an
employee or delegates a business operation.
"""

from central import encode, ident
from office_files import fail, sha
from office_wedrive import digest

OPERATOR = "local-operator"
PROVIDERS = ("wedrive", "inventory")


def _operator(actor):
    if actor != OPERATOR:
        fail(403, "Local operator required")


def _ids(v):
    if type(v) is not list or len(v) > 2048:
        fail(400, "Expected bounded identifier list")
    ids = sorted(ident(x) for x in v)
    if len(ids) != len(set(ids)):
        fail(400, "Repeated assignment")
    return ids


def _record(row):
    if type(row) is not dict or set(row) != {
        "person",
        "active",
        "projects",
        "teams",
        "retain",
        "sources",
    }:
        fail(400, "Expected complete employee change")
    if row["person"] == OPERATOR:
        fail(400, "Reserved operator name")
    active = row["active"]
    sources = row["sources"]
    if type(active) is not bool or type(sources) is not list or len(sources) > 128:
        fail(400, "Invalid employee assignment")
    links = []
    for x in sources:
        if (
            type(x) is not dict
            or set(x) != {"team", "provider", "subject"}
            or x["provider"] not in PROVIDERS
        ):
            fail(400, "Invalid source assignment")
        links.append({k: ident(v) for k, v in x.items()})
    result = {k: _ids(row[k]) for k in ("projects", "teams", "retain")}
    if not active and (links or any(result.values())):
        fail(400, "Suspension must remove all assignments")
    return dict(
        person=ident(row["person"]),
        active=active,
        **result,
        sources=sorted(links, key=encode),
    )


def _normalize(records):
    if type(records) is not list or not 1 <= len(records) <= 128:
        fail(400, "Expected a bounded nonempty batch")
    ordered = sorted((_record(r) for r in records), key=lambda r: r["person"])
    if len({r["person"] for r in ordered}) != len(ordered):
        fail(400, "Repeat employee")
    return ordered


class Staff:
    def __init__(self, app):
        self.app = app

    def state(self, actor):
        # Adapters also obtain revisions outside a request. Serialize those
        # reads with the owner, including rollback of an unfinished handover.
        with self.app.cv:
            return self.app.one(
                "SELECT active,revision FROM staff WHERE person=?", (actor,)
            )

    def current(self, operator, person):
        """Private operator projection, including direct exceptions to review."""
        _operator(operator)
        a = self.app
        with a.cv:
            if not a.one("SELECT 1 FROM persons WHERE id=?", (ident(person),)):
                fail()
            row = self.state(person)
            direct = [
                r[0]
                for r in a.db.execute(
                    "SELECT DISTINCT doc FROM grants WHERE whom=? ORDER BY doc",
                    ("p:" + person,),
                )
            ]
            sources = [
                dict(r)
                for r in a.db.execute(
                    "SELECT team,provider,subject FROM staff_sources WHERE person=?",
                    (person,),
                )
            ]
            return dict(
                revision=row["revision"] if row else None,
                person=person,
                active=bool(row["active"]) if row else True,
                projects=[
                    r[0]
                    for r in a.db.execute(
                        "SELECT project FROM members WHERE person=? ORDER BY project",
                        (person,),
                    )
                ],
                teams=[
                    r[0]
                    for r in a.db.execute(
                        "SELECT team FROM team_members WHERE person=? ORDER BY team",
                        (person,),
                    )
                ],
                retain=direct,
                sources=sorted(sources, key=encode),
            )

    def source(self, token, provider, company, document):
        """Resolve the approved external identity. No reader-supplied actor."""
        a = self.app
        with a.cv:
            actor = a.identity(token)
            row = a.one(
                """SELECT s.subject,t.id AS team,m.revision
                   FROM staff_sources s JOIN staff m ON m.person=s.person AND m.active=1
                   JOIN team_members x ON x.team=s.team AND x.person=m.person
                   JOIN teams t ON t.id=x.team JOIN docs d ON d.project=t.project
                   JOIN project_entities p ON p.project=d.project AND p.entity=s.company
                   WHERE s.person=? AND s.company=? AND s.provider=? AND d.id=?""",
                (actor, ident(company), ident(provider), ident(document)),
            )
            if not row:
                fail(403, "No delegated source identity for this project")
            a.need(actor, document, "read")
            return dict(row, person=actor, company=company, provider=provider)

    def _validate(self, records):
        a = self.app
        owners = {r["person"] for r in records}
        subjects = {
            (c, k, u.lower())
            for p, c, k, u in a.db.execute(
                "SELECT person,company,provider,subject FROM staff_sources"
            )
            if p not in owners
        }
        links = {}
        for row in records:
            person = row["person"]
            for project in row["projects"]:
                if not a.one("SELECT 1 FROM projects WHERE id=?", (project,)):
                    fail(400, "Unknown project")
            companies = {}
            for team in row["teams"]:
                group = a.one(
                    """SELECT t.project,e.entity FROM teams t
                    LEFT JOIN project_entities e ON e.project=t.project WHERE t.id=?""",
                    (team,),
                )
                if not group or group[0] not in row["projects"]:
                    fail(400, "Team outside employee projects")
                companies[team] = group[1]
            links[person] = []
            assigned = set()
            for link in row["sources"]:
                company = companies.get(link["team"])
                account = (company, link["provider"], link["subject"].lower())
                if not company or account[:2] in assigned or account in subjects:
                    fail(409, "Missing company role or ambiguous account")
                assigned.add(account[:2])
                subjects.add(account)
                links[person].append(
                    (person, company, link["provider"], link["subject"], link["team"])
                )
            for doc in row["retain"]:
                old = a.one(
                    """SELECT d.project FROM docs d JOIN grants g ON d.id=g.doc
                    WHERE d.id=? AND g.whom=?""",
                    (doc, "p:" + person),
                )
                if not old or old[0] not in row["projects"]:
                    fail(
                        409, "Only an existing in-project direct grant may be retained"
                    )
        return links

    def _impact(self, person, now, facts):
        """Bind the private identities, show counts only on the plan.

        A replacement login or a different pending request can leave a count
        unchanged. Neither may be cancelled by approving an older preview.
        """

        def rows(sql):
            return [tuple(r) for r in self.app.db.execute(sql, (person,))]

        sessions = rows("SELECT token,expires FROM auth WHERE person=? ORDER BY token")
        requests = rows(
            "SELECT id FROM requests WHERE actor=? AND state='pending' ORDER BY id"
        )
        feeds = rows(
            "SELECT id,scan FROM drive_feeds WHERE owner=? AND revoked IS NULL ORDER BY id"
        )
        proposals = rows("""SELECT id,state FROM proposals WHERE actor=?
                     AND state IN ('pending','approved','inflight','unknown') ORDER BY id""")
        counts = {}
        for _, state in proposals:
            counts[state] = counts.get(state, 0) + 1
        facts.append([person, sessions, requests, feeds, proposals])
        return dict(
            sessions=sum(end > now for _, end in sessions),
            requests=len(requests),
            feeds=len(feeds),
            outgoing=counts,
        )

    def _plan(self, records):
        a = self.app
        links = self._validate(records)
        prior = {}
        changed = []
        affected = set()
        for change in records:
            name = change["person"]
            old = None
            if a.one("SELECT 1 FROM persons WHERE id=?", (name,)):
                old = self.current(OPERATOR, name)
                if old["revision"] and dict(change, revision=old["revision"]) == old:
                    continue
            elif not change["active"]:
                fail(400, "Cannot suspend a missing account")
            prior[name] = old
            changed.append(name)
            groups = set(change["teams"]) ^ (set(old["teams"]) if old else set())
            for team in sorted(groups):
                affected.update(a._team_documents(team))
            if old:
                affected.update(set(old["retain"]) - set(change["retain"]))
        if not changed:
            fail(409, "No assignment change")
        # Re-evaluate effective grants including alternatives, not just group IDs.
        assignments = {r["person"]: r for r in records if r["person"] in prior}
        people = []
        all_affected = set(affected)
        facts = []
        now = a.now()
        for name in changed:
            new = assignments[name]
            old = prior[name]
            direct = []
            before = set()
            after = set()
            previous = set(old["teams"]) if old else set()
            groups = previous | set(new["teams"])
            for d, project, whom, action, expiry in a.db.execute(
                """
                SELECT g.doc,d.project,g.whom,g.action,g.expires FROM grants g
                JOIN docs d ON d.id=g.doc WHERE g.whom=? OR substr(g.whom,1,2)='g:'
                ORDER BY 1,3,4""",
                ("p:" + name,),
            ):
                personal = whom.startswith("p:")
                if not personal and whom[2:] not in groups:
                    continue
                if personal:
                    direct.append(
                        dict(
                            doc=d,
                            action=action,
                            expires=expiry,
                            retain=d in new["retain"],
                        )
                    )
                active = expiry is None or expiry > now
                facts.append([name, d, project, whom, action, expiry, active])
                if not active:
                    continue
                if expiry is not None:
                    a._valid_until(expiry)
                if (
                    old
                    and project in old["projects"]
                    and (personal or whom[2:] in previous)
                ):
                    before.add((d, action))
                if project in new["projects"] and (
                    d in new["retain"] if personal else whom[2:] in new["teams"]
                ):
                    after.add((d, action))
            lost = before - after
            gained = after - before
            all_affected.update(d for d, _ in lost | gained)
            people.append(
                dict(
                    person=name,
                    previous=old,
                    direct=direct,
                    desired=new,
                    lost=[list(x) for x in sorted(lost)],
                    gained=[list(x) for x in sorted(gained)],
                    **self._impact(name, now, facts),
                )
            )
        risks = []
        docs = []
        for doc in sorted(all_affected):
            docs.append(
                tuple(a.one("SELECT id,head,epoch FROM docs WHERE id=?", (doc,)))
            )
            if not any(d == doc and k == "grant" for p in people for d, k in p["lost"]):
                continue
            keep = [
                r
                for r in people
                if (
                    ([doc, "grant"] in r["gained"])
                    or (
                        [doc, "grant"] not in r["lost"]
                        and a.allowed(r["person"], doc, "grant")
                    )
                )
            ]
            if keep:
                continue
            # The last unaffected administrator can lose their grant while
            # we are writing. Fence only the longest surviving alternative.
            other = []
            for (name,) in a.db.execute(
                "SELECT m.person FROM members m JOIN docs d ON m.project=d.project WHERE d.id=? ORDER BY 1",
                (doc,),
            ):
                if name not in assignments:
                    grant = a._active_grant(name, doc, "grant")
                    if grant is not None:
                        other.append(grant[0])
            if not other:
                risks.append(doc)
            elif None not in other:
                a._valid_until(max(other))
        view = dict(
            people=people, unmanaged_after=risks, invalidated_documents=sorted(affected)
        )
        pin = sha(encode(["staff.v1", records, view, facts, docs, links]).encode())
        return dict(view, pin=pin), links

    def preview(self, operator, records):
        _operator(operator)
        with self.app.cv:
            return self._plan(_normalize(records))[0]

    def apply(self, operator, records, pin, nonce):
        _operator(operator)
        records = _normalize(records)
        digest(pin)
        a = self.app
        with a.tx():

            def save():
                view, links = self._plan(records)
                if pin != view["pin"]:
                    fail(409, "Personnel plan changed")
                rev = a.event("staff", pin, operator)
                people = view["people"]
                for member in people:
                    name = member["person"]
                    a.db.execute("DELETE FROM staff_sources WHERE person=?", (name,))
                for member in people:
                    self._replace(member, rev)
                    a.fault("staff-after-employee")
                for member in people:
                    a.db.executemany(
                        "INSERT INTO staff_sources(person,company,provider,subject,team) VALUES(?,?,?,?,?)",
                        links[member["person"]],
                    )
                for doc in view["invalidated_documents"]:
                    a.db.execute("UPDATE docs SET epoch=epoch+1 WHERE id=?", (doc,))
                    a.reconcile(doc, rev)
                return dict(
                    revision=rev,
                    pin=pin,
                    changed=[p["person"] for p in people],
                    unmanaged_after=view["unmanaged_after"],
                )

            return a.remember(operator, "staff.apply", nonce, [pin, records], save)

    def _replace(self, member, revision):
        a = self.app
        do = a.db.execute
        name = member["person"]
        new = member["desired"]
        old = member["previous"]
        if not old:
            do("INSERT INTO persons(id) VALUES(?)", (name,))
            old = dict(projects=[], teams=[], retain=[])
        do(
            """INSERT INTO staff(person,active,revision) VALUES(?,?,?)
              ON CONFLICT(person) DO UPDATE SET active=excluded.active,revision=excluded.revision""",
            (name, int(new["active"]), revision),
        )
        # Drop login authority. Personal ERP grants consult the same auth row.
        # Do not mutate in-memory sessions or publish revocations before commit.
        do("DELETE FROM auth WHERE person=?", (name,))
        for (feed,) in do(
            "SELECT id FROM drive_feeds WHERE owner=? AND revoked IS NULL", (name,)
        ).fetchall():
            a.drive._close(feed)
        do(
            "UPDATE requests SET state='declined' WHERE actor=? AND state='pending'",
            (name,),
        )
        do(
            """UPDATE proposals SET state='not_submitted'
               WHERE actor=? AND state IN ('pending','approved')""",
            (name,),
        )
        for project in sorted(set(new["projects"]) - set(old["projects"])):
            do("INSERT INTO members VALUES(?,?)", (name, project))
        for group in sorted(set(new["teams"]) - set(old["teams"])):
            a._join_team(name, group, revision)
        for doc in sorted(set(old["retain"]) - set(new["retain"])):
            do("DELETE FROM grants WHERE whom=? AND doc=?", ("p:" + name, doc))
        for team in sorted(set(old["teams"]) - set(new["teams"])):
            do("DELETE FROM team_members WHERE person=? AND team=?", (name, team))
        for project in sorted(set(old["projects"]) - set(new["projects"])):
            do("DELETE FROM members WHERE person=? AND project=?", (name, project))
