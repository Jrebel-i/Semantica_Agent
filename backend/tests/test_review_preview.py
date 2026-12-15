from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_regeneration import REQUEST
from test_regeneration import review as review


def test_adopt_requires_matching_revision_and_unmodified_preview(review):
    client, path, run, _ = review
    queued = data(client.post(path + "/re-reason", json=REQUEST))
    payload = dict(preview_id=queued["preview_id"], expected_revision=2)
    edit = path + "/draft"
    assert client.patch(edit, json=payload).status_code == 409
    assert run() == "succeeded"
    assert client.patch(edit, json=dict(payload, summary="替换")).status_code == 422
    assert client.patch(edit, json=dict(payload, preview_id="other")).status_code == 409
    result = data(client.patch(edit, json=payload))
    assert result["current_revision"] == 3 and result["status"] == "pending_review"
    assert client.patch(edit, json=payload).status_code == 409
    assert data(client.get(path + "/re-reason")) is None
