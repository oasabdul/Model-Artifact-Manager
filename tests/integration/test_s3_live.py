from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.integration


@pytest.mark.skipif(
    not (
        os.environ.get("PAI_RUN_S3_INTEGRATION")
        and os.environ.get("S3_BUCKET")
    ),
    reason="set PAI_RUN_S3_INTEGRATION=1 and S3_BUCKET to exercise a real S3 endpoint",
)
def test_real_s3_client_can_head_bucket_prefix() -> None:
    import boto3

    client = boto3.session.Session().client(
        "s3",
        endpoint_url=os.environ.get("S3_ENDPOINT"),
        region_name=os.environ.get("AWS_REGION"),
    )
    bucket = os.environ["S3_BUCKET"]
    response = client.list_objects_v2(Bucket=bucket, MaxKeys=1)
    assert "KeyCount" in response
