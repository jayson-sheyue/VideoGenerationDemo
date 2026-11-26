import asyncio
import json
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import imageio_ffmpeg
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.jobs import Job, JobStatus, job_store
from app.main import app
from app.playback import PlaybackAssets, stream_object
from app.workspace import RecordStore, owner_for


class Upstream:
    def __init__(self, status=206, body=b'0123456789'):
        self.status_code = status
        self.headers = {'Content-Length': str(len(body)), 'Content-Range': 'bytes 0-9/100', 'ETag': 'version-1'}
        self.body, self.closed = body, False

    def iter_content(self, size):
        yield self.body

    def close(self):
        self.closed = True


class RangeTests(unittest.TestCase):
    def test_upstream_range_forwarded_response_streamed_and_closed(self):
        upstream = Upstream()
        with patch('app.playback.open_object', return_value=upstream) as open_media:
            response = stream_object('gs://example/video.mp4', 'bytes=0-9')
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers['content-range'], 'bytes 0-9/100')
            self.assertEqual(response.headers['cache-control'], 'private, max-age=3600')
            self.assertEqual(response.headers['vary'], 'Cookie')
            async def read():
                return b''.join([chunk async for chunk in response.body_iterator])
            self.assertEqual(asyncio.run(read()), b'0123456789')
            self.assertTrue(upstream.closed)
            open_media.assert_called_once_with('gs://example/video.mp4', byte_range='bytes=0-9')

    def test_bad_ranges_and_errors_are_not_reported_as_playable(self):
        from app.playback import open_object
        with patch('app.playback._bearer', return_value='test-placeholder'):
            for value in ['bytes=0-1,4-5', 'garbage', 'bytes=-']:
                with self.assertRaises(HTTPException) as error:
                    open_object('gs://example/video.mp4', byte_range=value)
                self.assertEqual(error.exception.status_code, 416)
        for status in [404, 403, 416, 503]:
            upstream = Upstream(status)
            with patch('app.playback.open_object', return_value=upstream):
                if status == 416:
                    self.assertEqual(stream_object('gs://example/v.mp4').status_code, 416)
                else:
                    with self.assertRaises(HTTPException):
                        stream_object('gs://example/v.mp4')
                self.assertTrue(upstream.closed)


class DerivativeTests(unittest.TestCase):
    def test_existing_cloud_preview_does_not_wait_for_the_encode_queue(self):
        with tempfile.TemporaryDirectory() as root:
            assets = PlaybackAssets(root)
            gate = threading.Event()
            blocker = assets.pool.submit(gate.wait, 5)
            job = Job(id='existing', video_uri='gs://example/old.mp4')
            with patch.object(assets, '_restore', return_value={'version': 'v1', 'key': assets.key(job), 'bytes': 100}):
                self.assertTrue(assets.existing(job))
                self.assertTrue(assets.status(job)['ready'])
                self.assertNotIn(assets.key(job), assets.futures)
            gate.set(); blocker.result(); assets.pool.shutdown()

    def test_actual_ffmpeg_keeps_audio_dimensions_duration_and_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'original.mp4'
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            subprocess.run([ffmpeg, '-y', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=24',
                            '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '2', '-c:v', 'libx264',
                            '-threads', '2', '-preset', 'ultrafast', '-c:a', 'aac', str(source)],
                           check=True, capture_output=True)
            original = source.read_bytes()
            job = Job(id='fixture', owner='local', status=JobStatus.completed, video_path=str(source), duration_sec=2)
            assets = PlaybackAssets(Path(tmp) / 'cache')
            with patch.object(assets, '_restore', return_value=None), patch.object(assets, 'cloud_prefix', return_value=None):
                assets.status(job)
                future = assets.futures[assets.key(job)]
                assets.status(job)
                self.assertIs(assets.futures[assets.key(job)], future)
                future.result(timeout=30)
            self.assertTrue(assets.ready(job))
            preview, _ = assets.artifact(job, 'preview.mp4')
            poster, _ = assets.artifact(job, 'poster.jpg')
            self.assertTrue(poster.read_bytes().startswith(b'\xff\xd8'))
            self.assertLess(preview.stat().st_size, source.stat().st_size)
            data = preview.read_bytes()
            self.assertLess(data.index(b'moov'), data.index(b'mdat'))
            probe = subprocess.run([ffmpeg, '-i', str(preview), '-f', 'null', '-'], capture_output=True, text=True, check=True)
            self.assertIn('1280x720', probe.stderr)
            self.assertIn('Audio: aac', probe.stderr)
            self.assertIn('Duration: 00:00:02.', probe.stderr)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(job.status, JobStatus.completed)
            # Reopening/restarting restores a prepared derivative, without another encode.
            second = PlaybackAssets(assets.root)
            with patch.object(second, '_upload') as upload:
                second.status(job)
                second.futures[second.key(job)].result(timeout=10)
                self.assertTrue(second.ready(job))
                upload.assert_not_called()
            assets.pool.shutdown(); second.pool.shutdown()

    def test_preparation_failure_retains_original_and_cools_down(self):
        with tempfile.TemporaryDirectory() as root:
            assets = PlaybackAssets(root)
            job = Job(id='bad', status=JobStatus.completed, video_uri='gs://example/a.mp4')
            with patch.object(assets, '_restore', side_effect=RuntimeError('temporary failure')):
                assets.status(job)
                future = assets.futures[assets.key(job)]
                future.result(timeout=5)
                self.assertEqual(assets.status(job)['state'], 'unavailable')
                self.assertIs(assets.futures[assets.key(job)], future)
            self.assertEqual(job.video_uri, 'gs://example/a.mp4')
            self.assertEqual(job.status, JobStatus.completed)
            assets.pool.shutdown()


class PlaybackApiTests(unittest.TestCase):
    def test_range_and_cached_derivatives_are_scoped_to_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordStore(tmp)
            assets = PlaybackAssets(Path(tmp) / 'media')
            job_store._jobs.clear(); job_store.loaded.clear(); job_store.saved.clear()
            job_store._lock = asyncio.Lock()
            with patch('app.main.default_store', return_value=store), patch('app.main.playback_assets', assets), TestClient(app) as client:
                client.get('/api/workspace')
                owner = owner_for(client.cookies.get('omni_workspace'))
                job = Job(id='media', owner=owner, status=JobStatus.completed, video_uri='gs://example/v.mp4')
                job_store._jobs[job.id] = job; job_store.loaded.add(owner)
                upstream = Upstream()
                with patch('app.playback.open_object', return_value=upstream):
                    response = client.get('/api/jobs/media/stream', headers={'Range': 'bytes=0-9'})
                self.assertEqual(response.content, b'0123456789')
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers['cache-control'], 'private, max-age=3600')
                directory = assets.directory(job); directory.mkdir()
                (directory / 'preview.mp4').write_bytes(b'preview')
                (directory / 'poster.jpg').write_bytes(b'jpeg')
                assets.states[assets.key(job)] = {'ready': True, 'state': 'ready', 'bytes': 7}
                info = client.get('/api/jobs/media/playback').json()
                self.assertTrue(info['ready'])
                self.assertTrue(job.meta['playback_ready'])
                self.assertEqual(client.get(info['smooth_url']).content, b'preview')
                self.assertEqual(client.get(info['poster_url']).content, b'jpeg')
                client.post('/api/workspace', json={'recovery_key': 'b' * 64})
                for url in [info['smooth_url'], info['poster_url'], '/api/jobs/media/playback']:
                    self.assertEqual(client.get(url).status_code, 404)
            assets.pool.shutdown()
            job_store._jobs.clear(); job_store.loaded.clear(); job_store.saved.clear(); job_store.repository = None


if __name__ == '__main__':
    unittest.main()
