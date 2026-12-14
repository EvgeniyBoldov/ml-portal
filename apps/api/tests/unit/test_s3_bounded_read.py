from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.s3_client import ObjectSizeLimitExceeded, S3Client


@pytest.mark.asyncio
@pytest.mark.parametrize('declared_size,read_size', [(10, None), (None, 5)])
async def test_get_object_closes_oversize_body(declared_size, read_size):
    stream = BytesIO(b'0123456789')
    body = SimpleNamespace(read=Mock(side_effect=stream.read), close=Mock(side_effect=stream.close))
    store = S3Client()
    store.client = SimpleNamespace(get_object=lambda **_: {'Body': body, 'ContentLength': declared_size})

    with pytest.raises(ObjectSizeLimitExceeded):
        await store.get_object('rag', 'original', max_bytes=4)

    if read_size is None:
        body.read.assert_not_called()
    else:
        body.read.assert_called_once_with(read_size)
    assert stream.closed
