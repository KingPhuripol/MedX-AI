"""File download through the backend and the upload type rules (S1-R60)."""

import hashlib

from medx_contracts.examples import PATIENT

from .conftest import login

PNG = b"\x89PNG fake image bytes for download"


def upload(client, headers, data: bytes = PNG, content_type: str = "image/png", patient_id: str = PATIENT):
    return client.post(
        f"/patients/{patient_id}/files", files={"file": ("f", data, content_type)}, headers=headers
    )


def test_download_streams_the_bytes_with_cache_headers(client, s3):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    ref = upload(client, nurse).json()
    sha = hashlib.sha256(PNG).hexdigest()
    r = client.get(f"/patients/{PATIENT}/files/{sha}", headers=doctor)
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == ref["content_type"] == "image/png"
    assert r.headers["etag"] == f'"{sha}"'
    assert r.headers["content-length"] == str(len(PNG))
    assert r.headers["content-disposition"] == "inline"
    assert r.headers["cache-control"].startswith("private, max-age=")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_if_none_match_gets_304(client, s3):
    nurse = login(client, "nurse-demo")
    upload(client, nurse)
    sha = hashlib.sha256(PNG).hexdigest()
    url = f"/patients/{PATIENT}/files/{sha}"
    for value in (f'"{sha}"', f'W/"{sha}"', f'"other", "{sha}"', "*"):
        r = client.get(url, headers=nurse | {"If-None-Match": value})
        assert r.status_code == 304 and r.content == b"", value
        assert r.headers["etag"] == f'"{sha}"'
    assert client.get(url, headers=nurse | {"If-None-Match": '"other"'}).status_code == 200


def test_download_is_per_patient(client, s3):
    nurse = login(client, "nurse-demo")
    upload(client, nurse)
    sha = hashlib.sha256(PNG).hexdigest()
    other = client.post("/patients", json={"display_name": "Synthetic B"}, headers=nurse).json()["patient_id"]
    r = client.get(f"/patients/{other}/files/{sha}", headers=nurse)
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    assert client.get(f"/patients/{PATIENT}/files/{'0' * 64}", headers=nurse).status_code == 404
    assert client.get(f"/patients/{PATIENT}/files/not-a-hash", headers=nurse).status_code == 422
    assert client.get(f"/patients/{PATIENT}/files/{sha}").status_code == 401


def test_seeded_cxr_can_be_downloaded(client, s3):
    nurse = login(client, "nurse-demo")
    item = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json() if i["item_id"] == "it-cxr")
    r = client.get(f"/patients/{PATIENT}/files/{item['file']['sha256']}", headers=nurse)
    assert r.status_code == 200 and hashlib.sha256(r.content).hexdigest() == item["file"]["sha256"]


def test_missing_object_is_a_storage_error(client, s3, caplog):
    nurse = login(client, "nurse-demo")
    ref = upload(client, nurse, b"\x89PNG soon gone").json()
    s3.delete_object(Bucket="medx-test-files", Key=ref["uri"].removeprefix("s3://medx-test-files/"))
    r = client.get(f"/patients/{PATIENT}/files/{ref['sha256']}", headers=nurse)
    assert r.status_code == 502 and r.json()["code"] == "storage_error"
    logged = " ".join(rec.getMessage() for rec in caplog.records)
    assert "storage" in logged and PATIENT not in logged and ref["uri"] not in logged


def test_upload_content_types(client, s3):
    nurse = login(client, "nurse-demo")
    for content_type in ("text/html", "application/javascript", "image/svg+xml", "application/pdf"):
        r = upload(client, nurse, b"<html>" + content_type.encode(), content_type)
        assert r.status_code == 415 and r.json()["code"] == "unsupported_type", content_type
    allowed = {
        "image/jpeg": "image/jpeg",
        "application/dicom": "application/dicom",
        "application/gzip": "application/gzip",
        "audio/wav": "audio/wav",
        "audio/mpeg": "audio/mpeg",
        "audio/ogg": "audio/ogg",
        "audio/webm;codecs=opus": "audio/webm",  # what MediaRecorder sends; stored without parameters
        "application/octet-stream": "application/octet-stream",
    }
    for sent, stored in allowed.items():
        r = upload(client, nurse, sent.encode(), sent)
        assert r.status_code == 201 and r.json()["content_type"] == stored, sent
        got = client.get(f"/patients/{PATIENT}/files/{r.json()['sha256']}", headers=nurse)
        assert got.headers["content-type"].startswith(stored)


def test_old_rows_with_other_types_download_as_plain_bytes():
    from medx_backend.storage import served_type

    assert served_type("text/html") == "application/octet-stream"
    assert served_type(None) == "application/octet-stream"
    assert served_type("Image/PNG; x=1") == "image/png"
