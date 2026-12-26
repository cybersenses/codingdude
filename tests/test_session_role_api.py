# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""R114: the session's role is operator-chosen and validated at the boundary."""
from fastapi.testclient import TestClient

from codingdude.server import create_app

TEST_TOKEN = "cd-" + "integration"


def client(tmp_path):
    import os

    os.environ["CODEDUDE_HOME"] = str(tmp_path / "home")
    app = create_app(home=tmp_path / "home", token=TEST_TOKEN, allow_testclient=True)
    return TestClient(app, headers={"Authorization": f"Bearer {TEST_TOKEN}"})


def _session(c, tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    r = c.post("/sessions", json={"workdir": str(workdir)})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def test_role_defaults_to_none_meaning_main(tmp_path):
    c = client(tmp_path)
    sid = _session(c, tmp_path)
    assert c.get(f"/sessions/{sid}/role").json()["role"] is None


def test_role_round_trips(tmp_path):
    c = client(tmp_path)
    sid = _session(c, tmp_path)
    r = c.post(f"/sessions/{sid}/role", json={"role": "coder"})
    assert r.status_code == 200, r.text
    assert c.get(f"/sessions/{sid}/role").json()["role"] == "coder"
    # clearing returns the session to the `main` role
    assert c.post(f"/sessions/{sid}/role", json={"role": None}).status_code == 200
    assert c.get(f"/sessions/{sid}/role").json()["role"] is None


def test_unknown_role_is_rejected_naming_the_registry(tmp_path):
    c = client(tmp_path)
    sid = _session(c, tmp_path)
    r = c.post(f"/sessions/{sid}/role", json={"role": "chief-of-staff"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "chief-of-staff" in detail
    assert "main" in detail
