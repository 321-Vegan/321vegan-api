"""Publish the products database as open data (ODbL) in the public bucket.

The products database comes partly from Open Food Facts: its licence (ODbL)
asks to offer it to anyone, see the website (CGU, article 9, and the open
data page). This builds the same SQLite file as the app's export
(build_products_sqlite), gzips it and uploads it, then a small JSON that
describes it (date, counts, size), both readable by anyone:

    open-data/321vegan-produits.db.gz
    open-data/321vegan-produits.json

Their URL is S3_STORAGE_URL followed by the key. Run once a month, on the
1st: make open-data.
"""
import gzip
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from io import BytesIO

from app.database.session import SessionLocal
from app.log import get_logger
from app.routes.export import LICENSE, build_products_sqlite

log = get_logger(__name__)

DATABASE_FILENAME = "321vegan-produits.db.gz"
DATABASE_KEY = f"open-data/{DATABASE_FILENAME}"
METADATA_KEY = "open-data/321vegan-produits.json"
# Replaced every month under the same key
CACHE_CONTROL = "public, max-age=3600"


def publish_open_data(db, storage, now: datetime | None = None) -> dict:
    """
    Build the products database, gzipped, and upload it with its
    description. The database first: the description never announces a
    file that isn't there yet.

    Parameters:
        db (Session): The database session.
        storage (S3FileManager): Where to upload, with upload_public_file.
        now (datetime | None): The generation date, now (UTC) by default.

    Returns:
        dict: The uploaded description.
    """
    generated_at = now or datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "321vegan-produits.db")
        stats = build_products_sqlite(db, path, generated_at)

        gzip_path = f"{path}.gz"
        with open(path, "rb") as source, gzip.open(gzip_path, "wb") as target:
            shutil.copyfileobj(source, target)
        size = os.path.getsize(gzip_path)

        with open(gzip_path, "rb") as file:
            storage.upload_public_file(
                DATABASE_KEY, file,
                content_type="application/gzip",
                cache_control=CACHE_CONTROL,
                content_disposition=f'attachment; filename="{DATABASE_FILENAME}"',
            )

    metadata = {
        "updated_at": generated_at.isoformat(timespec="seconds"),
        "file": DATABASE_KEY,
        "size": size,
        "products": stats["products"],
        "brands": stats["brands"],
        "license": LICENSE["license"],
        "license_url": LICENSE["license_url"],
        "attribution": LICENSE["attribution"],
        "required_notice": LICENSE["required_notice"],
        "attribution_guidelines": LICENSE["attribution_guidelines"],
    }
    storage.upload_public_file(
        METADATA_KEY,
        BytesIO(json.dumps(metadata, ensure_ascii=False).encode("utf-8")),
        content_type="application/json; charset=utf-8",
        cache_control=CACHE_CONTROL,
    )
    return metadata


if __name__ == "__main__":
    from app.services.s3_file_manager import s3_file_manager

    session = SessionLocal()
    try:
        published = publish_open_data(session, s3_file_manager)
        log.info("Published open data: %s products, %s brands, %s bytes",
                 published["products"], published["brands"], published["size"])
    finally:
        session.close()
