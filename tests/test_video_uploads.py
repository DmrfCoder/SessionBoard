"""Video media storage, streaming, visual companions and host compatibility."""
import http.client
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_board_http as board_http
from tatai import paths
from tatai.core import prompts, uploads, video_media
from tatai.web import routes
from tatai.web.handlers import sessions
import followup_outbox

SID = board_http.SID
OTHER = board_http.NATIVE_SID
NAME = 'a' * 24
MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 12


class VideoHelpersTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in [('UPLOADS_DIR', self.root / 'uploads'),
                            ('DRAFTS_DIR', self.root / 'drafts')]:
            item = patch.object(paths, name, value)
            item.start()
            self.addCleanup(item.stop)

    def media(self, suffix='mp4', owner=SID):
        path = paths.UPLOADS_DIR / owner / (NAME + '.' + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MP4)
        return path

    def companions(self, video):
        video.with_suffix('.poster.jpg').write_bytes(board_http.PNG)
        video.with_suffix('.frames.jpg').write_bytes(board_http.PNG)
        video.with_suffix('.meta.json').write_text(json.dumps({
            'duration': 4.5, 'width': 1920, 'height': 1080,
            'has_audio': True, 'frame_timestamps': [0, 2, 4], 'size': 123}))

    def test_video_magic_and_formats(self):
        self.assertEqual(uploads.MAX_IMAGE_BYTES, 8 * 1024 * 1024)
        self.assertEqual(uploads.MAX_VIDEO_BYTES, 64 * 1024 * 1024)
        self.assertEqual(uploads.MAX_MESSAGE_IMAGES, 8)
        self.assertEqual(uploads.MEDIA_FORMATS, {**uploads.IMAGE_FORMATS, **uploads.VIDEO_FORMATS})
        for mime in ('video/mp4', 'video/m4v', 'video/x-m4v', 'video/quicktime'):
            valid = uploads.VIDEO_FORMATS[mime][1]
            self.assertTrue(valid(MP4), mime)
            for invalid in (b'', b'ftyp', b'\0\0\0\x04ftypisom', board_http.PNG):
                self.assertFalse(valid(invalid))
            for brand in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'avif', b'avis'):
                self.assertFalse(valid(MP4[:8] + brand + MP4[12:]))
        mov = uploads.VIDEO_FORMATS['video/quicktime'][1]
        for box in (b'moov', b'mdat', b'wide', b'free', b'skip', b'pnot'):
            self.assertTrue(mov(b'\0\0\0\x08' + box))
        self.assertFalse(mov(b'\0\0\0\x08ftyp'))
        webm = uploads.VIDEO_FORMATS['video/webm'][1]
        self.assertTrue(webm(b'\x1a\x45\xdf\xa3payload'))
        self.assertFalse(webm(MP4))

    def test_path_whitelists(self):
        self.assertIs(uploads.UPLOADED_MEDIA_PATH_RE, uploads.UPLOADED_IMAGE_PATH_RE)
        for ext in ('jpg', 'png', 'webp', 'gif', 'mp4', 'mov', 'webm', 'm4v'):
            url = f'/api/sessions/{SID}/uploads/{NAME}.{ext}'
            self.assertTrue(uploads.UPLOADED_MEDIA_PATH_RE.fullmatch(url))
            self.assertTrue(uploads.UPLOADED_SERVABLE_PATH_RE.fullmatch(url))
            self.assertTrue(uploads.UPLOADED_AGENT_READABLE_NAME_RE.fullmatch(f'{NAME}.{ext}'))
        for suffix in ('poster.jpg', 'frames.jpg', 'meta.json'):
            url = f'/api/sessions/{SID}/uploads/{NAME}.{suffix}'
            self.assertFalse(uploads.UPLOADED_MEDIA_PATH_RE.fullmatch(url))
            self.assertEqual(bool(uploads.UPLOADED_SERVABLE_PATH_RE.fullmatch(url)), suffix == 'poster.jpg')
            self.assertEqual(bool(uploads.UPLOADED_AGENT_READABLE_NAME_RE.fullmatch(f'{NAME}.{suffix}')), suffix != 'meta.json')
        for bad in (NAME + '.avi', '../' + NAME + '.mp4', 'a' * 23 + '.mp4', NAME + '.mp4/x'):
            self.assertFalse(uploads.UPLOADED_MEDIA_PATH_RE.fullmatch(f'/api/sessions/{SID}/uploads/{bad}'))

    def test_descriptor_and_prompt_backward_compatibility(self):
        image = self.media('png')
        expected = {'url': f'/api/sessions/{SID}/uploads/{image.name}', 'alt': '图片 1'}
        self.assertEqual(uploads.attachment_descriptor(SID, image.name, 1), expected)
        original = ('请查看并描述附件图片。' + prompts.BOARD_IMAGES_MARKER
                    + '以下是本轮用户上传的图片。请先使用 Read 读取这些本机文件，再回答用户：\n'
                    + json.dumps({'images': [{'id': image.name, 'path': str(image)}]}, ensure_ascii=False)
                    + '\n</codex-board-images>')
        self.assertEqual(prompts.image_prompt('', [image], tool='Read'), original)
        video = self.media()
        self.companions(video)
        desc = uploads.attachment_descriptor(SID, video.name, 2)
        self.assertEqual(desc, {'url': f'/api/sessions/{SID}/uploads/{video.name}',
                               'alt': '视频 2', 'kind': 'video', 'size': len(MP4),
                               'poster_url': f'/api/sessions/{SID}/uploads/{NAME}.poster.jpg',
                               'duration': 4.5, 'width': 1920, 'height': 1080})
        text = prompts.image_prompt('', [video], tool='Read')
        self.assertTrue(text.startswith('请查看并描述附件视频。'))
        self.assertIn('禁止使用 Read 等读图工具直接读取视频原文件', text)
        item = json.loads(text[text.index('{"images":'):text.index('\n</codex-board-images>')])['images'][0]
        self.assertEqual(item['kind'], 'video')
        self.assertEqual(item['keyframes_path'], str(video.with_suffix('.frames.jpg')))
        self.assertEqual(item['has_audio'], True)
        self.assertEqual(item['frame_timestamps'], [0, 2, 4])
        visible, attachments = prompts._presented_image_prompt(prompts.image_prompt('看附件', [image, video]))
        self.assertEqual(visible, '看附件')
        self.assertEqual(attachments, [expected, desc])
        self.assertTrue(prompts.image_prompt('', [image, video]).startswith('请查看并描述附件图片与视频。'))
        row = dict(session_id=SID, request_id='req', image_ids_json=json.dumps([image.name, video.name]),
                   text='', state='queued')
        self.assertEqual(followup_outbox.format_public(row)['images'], [expected, desc])

    def test_video_without_companions_and_descriptor_override(self):
        video = self.media()
        self.assertEqual(uploads.attachment_descriptor(SID, video.name, 1), {
            'url': f'/api/sessions/{SID}/uploads/{video.name}', 'alt': '视频 1',
            'kind': 'video', 'size': len(MP4)})
        item = json.loads(prompts.image_prompt('', [video]).split('\n')[-2])['images'][0]
        self.assertEqual(item, {'id': video.name, 'path': str(video), 'kind': 'video'})
        self.assertEqual(uploads.readable_upload_paths([video]), [video])
        self.companions(video)
        self.assertEqual(uploads.attachment_descriptor(SID, video.name, 1, base_dir=paths.UPLOADS_DIR),
                         uploads.attachment_descriptor(SID, video.name, 1))
        self.assertEqual(uploads.uploaded_servable_path(SID, NAME + '.poster.jpg'), video.with_suffix('.poster.jpg'))
        with self.assertRaises(ValueError):
            uploads.uploaded_servable_path(SID, NAME + '.frames.jpg')

    def test_partial_processing_keeps_successful_information(self):
        video = self.media()
        info = {'format': {'duration': '2'}, 'streams': [{'codec_type': 'video', 'width': 100, 'height': 80}]}
        def run(cmd, **kwargs):
            if cmd[0] == 'ffprobe':
                return Mock(stdout=json.dumps(info).encode())
            if 'tile=' in ' '.join(cmd):
                Path(cmd[-1]).write_bytes(b'partial')
                raise subprocess.CalledProcessError(1, cmd)
            Path(cmd[-1]).write_bytes(b'\xff\xd8\xffposter')
            return Mock()
        with patch.object(video_media, '_find_tool', side_effect=lambda name: name), patch.object(video_media.subprocess, 'run', side_effect=run):
            meta = video_media.process_uploaded_video(video)
        self.assertEqual(meta['duration'], 2)
        self.assertFalse(meta['has_audio'])
        self.assertIn('poster', meta)
        self.assertNotIn('keyframes', meta)
        self.assertNotIn('frame_timestamps', meta)
        self.assertEqual(set(p.name for p in video.parent.iterdir()), {video.name, NAME + '.meta.json', NAME + '.poster.jpg'})
        self.assertEqual(video.read_bytes(), MP4)

    def test_companion_copy_and_draft_adoption_are_streaming(self):
        video = self.media()
        self.companions(video)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('whole file read')):
            copied = uploads.followup_image_paths(OTHER, [video.name], request_session_id=SID)
        self.assertEqual(copied, [paths.UPLOADS_DIR / OTHER / video.name])
        self.assertEqual(len(video_media.companion_paths(copied[0])), 3)
        self.assertEqual(stat.S_IMODE(copied[0].stat().st_mode), 0o600)
        draft = paths.DRAFTS_DIR / OTHER / video.name
        draft.parent.mkdir(parents=True)
        draft.write_bytes(MP4)
        self.companions(draft)
        self.assertEqual(uploads.draft_images(OTHER, [draft.name]), [draft])
        adopted = uploads.adopt_draft_images([draft], SID)[0]
        self.assertEqual(len(video_media.companion_paths(adopted)), 3)
        self.assertFalse(draft.parent.exists())

    def test_host_read_permissions_and_isolation(self):
        video = self.media()
        self.companions(video)
        readable = uploads.readable_upload_paths([video])
        self.assertEqual(set(readable), {video, video.with_suffix('.poster.jpg'), video.with_suffix('.frames.jpg')})
        for path in readable:
            self.assertTrue(uploads.claude_can_read_upload(SID, {'file_path': str(path)}))
            self.assertTrue(uploads.antigravity_can_read_upload(SID, 'read_file', {'Path': str(path)}))
            self.assertFalse(uploads.claude_can_read_upload(OTHER, {'file_path': str(path)}))
        self.assertFalse(uploads.claude_can_read_upload(SID, {'file_path': str(video.with_suffix('.meta.json'))}))
        self.assertFalse(uploads.antigravity_can_read_upload(SID, 'write_file', {'Path': str(video)}))
        poster = video.with_suffix('.poster.jpg')
        poster.unlink()
        poster.symlink_to(video)
        self.assertFalse(uploads.claude_can_read_upload(SID, {'file_path': str(poster)}))
        self.assertFalse(uploads.antigravity_can_read_upload(SID, 'view_file', {'Path': str(poster)}))
        os.link(video, video.parent / 'linked')
        self.assertFalse(uploads.claude_can_read_upload(SID, {'file_path': str(video)}))
        self.assertFalse(uploads.antigravity_can_read_upload(SID, 'read_file', {'Path': str(video)}))

    def test_processing_without_tools_and_corrupt_metadata(self):
        video = self.media()
        with patch.object(video_media, '_find_tool', return_value=None):
            result = video_media.process_uploaded_video(video)
        self.assertEqual(result, {'size': len(MP4)})
        self.assertEqual(video.read_bytes(), MP4)
        self.assertEqual(stat.S_IMODE(video.with_suffix('.meta.json').stat().st_mode), 0o600)
        video.with_suffix('.meta.json').write_text('{broken')
        self.assertEqual(video_media.read_video_meta(video), {})
        video.with_suffix('.meta.json').write_text('{"duration": NaN, "width": -1, "has_audio": "yes"}')
        self.assertEqual(video_media.read_video_meta(video), {})

    def test_processing_tools_success_and_timeouts_cleanup(self):
        video = self.media()
        probe_info = {'format': {'duration': '12'}, 'streams': [
            {'codec_type': 'video', 'codec_name': 'h264', 'width': 1920, 'height': 1080},
            {'codec_type': 'audio'}]}
        calls = []
        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[0] == 'ffprobe':
                return Mock(stdout=json.dumps(probe_info).encode())
            Path(cmd[-1]).write_bytes(b'\xff\xd8\xffjpeg')
            return Mock()
        with patch.object(video_media, '_find_tool', side_effect=lambda name: name), patch.object(video_media.subprocess, 'run', side_effect=run):
            meta = video_media.process_uploaded_video(video)
        self.assertEqual(meta['duration'], 12)
        self.assertEqual(meta['codec'], 'h264')
        self.assertTrue(meta['has_audio'])
        self.assertEqual(meta['frame_timestamps'], [1, 3, 5, 7, 9, 11])
        self.assertEqual([c[1]['timeout'] for c in calls], [5, 6, 10])
        self.assertIn('tile=3x2', calls[-1][0][calls[-1][0].index('-vf') + 1])
        self.assertNotIn('drawtext', ' '.join(calls[-1][0]))
        for path in video_media.companion_paths(video):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for companion in video_media.companion_paths(video):
            companion.unlink()
        def timeout(cmd, **kwargs):
            if cmd[0] == 'ffmpeg':
                Path(cmd[-1]).write_bytes(b'partial')
            raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
        with patch.object(video_media, '_find_tool', side_effect=lambda name: name), patch.object(video_media.subprocess, 'run', side_effect=timeout):
            self.assertEqual(video_media.process_uploaded_video(video), {'size': len(MP4)})
        self.assertEqual(set(p.name for p in video.parent.iterdir()), {video.name, NAME + '.meta.json'})
        self.assertEqual(video.read_bytes(), MP4)

    @unittest.skipUnless(video_media._find_tool('ffmpeg') and video_media._find_tool('ffprobe'), 'ffmpeg unavailable')
    def test_real_video_visual_companions(self):
        video = paths.UPLOADS_DIR / SID / (NAME + '.mp4')
        video.parent.mkdir(parents=True)
        subprocess.run([video_media._find_tool('ffmpeg'), '-v', 'error', '-nostdin', '-y',
                        '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=12',
                        '-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=8000',
                        '-t', '3', '-c:v', 'mpeg4', '-c:a', 'aac', str(video)],
                       check=True, capture_output=True, timeout=10)
        meta = video_media.process_uploaded_video(video)
        self.assertAlmostEqual(meta['duration'], 3, delta=0.2)
        self.assertEqual((meta['width'], meta['height'], meta['has_audio']), (320, 240, True))
        self.assertEqual(len(meta['frame_timestamps']), 6)
        self.assertEqual(len(video_media.companion_paths(video)), 3)
        for suffix, bound in (('.poster.jpg', 720), ('.frames.jpg', 1920)):
            image = video.with_suffix(suffix)
            self.assertTrue(image.read_bytes().startswith(b'\xff\xd8\xff'))
            result = subprocess.run([video_media._find_tool('ffprobe'), '-v', 'error',
                                     '-select_streams', 'v:0', '-show_entries', 'stream=width,height',
                                     '-of', 'json', str(image)], check=True, capture_output=True, timeout=5)
            stream = json.loads(result.stdout)['streams'][0]
            self.assertLessEqual(max(stream['width'], stream['height']), bound)

    def test_tool_lookup_fallback_order(self):
        with patch.object(video_media.shutil, 'which', return_value='/bin/ffmpeg'):
            self.assertEqual(video_media._find_tool('ffmpeg'), '/bin/ffmpeg')
        with patch.object(video_media.shutil, 'which', return_value=None), patch.object(Path, 'is_file', return_value=True), patch.object(video_media.os, 'access', return_value=True):
            self.assertEqual(video_media._find_tool('ffmpeg'), '/opt/homebrew/bin/ffmpeg')


class VideoHTTPTest(unittest.TestCase):
    setUp = board_http.BoardHTTPTest.setUp
    stop = board_http.BoardHTTPTest.stop
    call = board_http.BoardHTTPTest.call

    def fetch(self, filename, *, method='GET', range_=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        headers = {'Range': range_} if range_ is not None else {}
        conn.request(method, f'/api/sessions/{SID}/uploads/{filename}', headers=headers)
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def upload(self, body=MP4, mime='video/mp4', draft=None):
        url = f'/api/drafts/{draft}/uploads' if draft else f'/api/sessions/{SID}/uploads'
        with patch.object(sessions, 'process_uploaded_video', return_value={}):
            status, body = self.call(url, 'POST', body, mime)
        return status, json.loads(body)

    def test_authenticated_empty_prompt_video_followup(self):
        browser = board_http.web_auth.Principal(kind='browser', is_local=True, via='local')
        request_id = 'http-empty-video-request'
        with patch.object(board_http.web_handler.Handler, '_resolve_current_principal',
                          return_value=(browser, None)):
            status, item = self.upload()
            self.assertEqual(status, 201)
            video_id = item['image_id']
            with patch.object(board_http.codex_turns, 'AppServerBridge') as bridge:
                status, raw = self.call(f'/api/sessions/{SID}/followup', 'POST', {
                    'prompt': '', 'intent_text': '', 'image_ids': [video_id],
                    'client_request_id': request_id,
                })
                self.assertEqual(status, 202, raw)
                bridge.return_value.start.assert_called_once()
                host_prompt = bridge.call_args.args[1]
        response = json.loads(raw)
        self.assertTrue(response['input_provenance']['provenance_verified'])
        expected = uploads.attachment_descriptor(SID, video_id, 1)
        for outbox in (response['outbox'], followup_outbox.list_unlanded(SID)):
            row = next(item for item in outbox if item['requestId'] == request_id)
            self.assertEqual(row['images'], [expected])
        self.assertIn('<codex-board-images>', host_prompt)
        self.assertIn(str(paths.UPLOADS_DIR / SID / video_id), host_prompt)
        self.assertIn('"kind": "video"', host_prompt)
        self.assertEqual(board_http.storage.list_human_input_events(self.folder, SID), [])

    def test_upload_types_limits_and_response(self):
        for mime, data, ext in [('video/mp4', MP4, 'mp4'), ('video/m4v', MP4, 'm4v'),
                                ('video/x-m4v', MP4, 'm4v'), ('video/quicktime', b'\0\0\0\x08moov', 'mov'),
                                ('video/webm', b'\x1a\x45\xdf\xa3data', 'webm')]:
            status, item = self.upload(data, mime)
            self.assertEqual(status, 201)
            self.assertTrue(item['image_id'].endswith('.' + ext))
            self.assertEqual(item['kind'], 'video')
            self.assertEqual(item['size'], len(data))
            self.assertEqual((paths.UPLOADS_DIR / SID / item['image_id']).read_bytes(), data)
        status, item = self.upload(board_http.PNG, 'image/png')
        self.assertEqual((status, item['kind'], item['size']), (201, 'image', len(board_http.PNG)))
        self.assertEqual(self.upload(MP4, 'video/avi')[0], 415)
        self.assertEqual(self.upload(board_http.PNG)[0], 400)
        self.assertEqual(self.upload(b'\0\0\0\x18ftypavif')[0], 400)
        with patch.object(sessions, 'MAX_VIDEO_BYTES', len(MP4)):
            self.assertEqual(self.upload(MP4)[0], 201)
            status, item = self.upload(MP4 + b'x')
            self.assertEqual(status, 413)
            self.assertIn('视频', item['error'])
        with patch.object(sessions, 'MAX_IMAGE_BYTES', 1):
            status, item = self.upload(board_http.PNG, 'image/png')
            self.assertEqual(status, 413)
            self.assertIn('图片', item['error'])

    def test_metadata_response_and_draft_count_excludes_companions(self):
        def process(video):
            video.with_suffix('.poster.jpg').write_bytes(board_http.PNG)
            video.with_suffix('.frames.jpg').write_bytes(board_http.PNG)
            video.with_suffix('.meta.json').write_text('{}')
            return {'duration': 1.5, 'width': 320, 'height': 240}
        with patch.object(sessions, 'process_uploaded_video', side_effect=process):
            for _ in range(16):
                status, body = self.call(f'/api/drafts/{OTHER}/uploads', 'POST', MP4, 'video/mp4')
                self.assertEqual(status, 201)
                item = json.loads(body)
                self.assertEqual(item['duration'], 1.5)
                self.assertEqual(item['width'], 320)
                self.assertIn('poster_url', item)
            self.assertEqual(self.call(f'/api/drafts/{OTHER}/uploads', 'POST', MP4, 'video/mp4')[0], 413)

    def test_range_streaming_head_and_poster(self):
        data = MP4 + bytes(range(256)) * 1024
        status, item = self.upload(data)
        self.assertEqual(status, 201)
        name = item['image_id']
        poster = paths.UPLOADS_DIR / SID / name
        poster.with_suffix('.poster.jpg').write_bytes(board_http.PNG)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('whole video read')), patch('tatai.core.image_preview.maybe_optimize_remote_image', side_effect=AssertionError('video optimized')):
            for range_, expected_status, expected in [(None, 200, data), ('bytes=0-9', 206, data[:10]),
                                                      ('bytes=24-', 206, data[24:]), ('bytes=-10', 206, data[-10:]),
                                                      ('bytes=-999999', 206, data), ('bytes=0-999999', 206, data)]:
                status, headers, body = self.fetch(name, range_=range_)
                self.assertEqual((status, body), (expected_status, expected))
                self.assertEqual(int(headers['Content-Length']), len(expected))
                self.assertEqual(headers['Accept-Ranges'], 'bytes')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(headers['Content-Type'], 'video/mp4')
                self.assertIn('immutable', headers['Cache-Control'])
                if status == 206:
                    self.assertTrue(headers['Content-Range'].endswith('/' + str(len(data))))
            for bad in ('bytes=999999-', 'bytes=9-2', 'bytes=-0', 'bytes=-', 'bytes=1-2,4-5', 'items=1-2'):
                status, headers, body = self.fetch(name, range_=bad)
                self.assertEqual((status, body), (416, b''))
                self.assertEqual(headers['Content-Range'], f'bytes */{len(data)}')
            status, headers, body = self.fetch(name, method='HEAD', range_='bytes=10-20')
            self.assertEqual((status, int(headers['Content-Length']), body), (206, 11, b''))
            self.assertEqual(headers['Content-Range'], f'bytes 10-20/{len(data)}')
        status, _, body = self.fetch(poster.stem + '.poster.jpg')
        self.assertEqual((status, body), (200, board_http.PNG))
        self.assertEqual(self.fetch(poster.stem + '.frames.jpg')[0], 404)

    def test_streaming_unit_bounds_and_invalid_cleanup(self):
        class BoundedReader(io.BytesIO):
            def read(self, size=-1):
                if not 0 < size <= 64 * 1024:
                    raise AssertionError(size)
                return super().read(size)
        handler = Mock()
        handler.server = self.board
        handler.valid_write_origin.return_value = True
        handler.headers = {'Content-Type': 'video/mp4', 'Content-Length': str(200000)}
        handler.rfile = BoundedReader(MP4 + b'x' * (200000 - len(MP4)))
        with patch.object(sessions, 'process_uploaded_video', return_value={}):
            sessions.SessionHandlers.handle_image_upload(handler, SID)
        self.assertEqual(handler.send_json.call_args.args[0], 201)
        count = len(list((paths.UPLOADS_DIR / SID).iterdir()))
        handler.rfile = BoundedReader(b'x' * 200000)
        sessions.SessionHandlers.handle_image_upload(handler, SID)
        self.assertEqual(handler.send_json.call_args.args[0], 400)
        self.assertTrue(handler.close_connection)
        self.assertEqual(len(list((paths.UPLOADS_DIR / SID).iterdir())), count)
        handler.rfile = BoundedReader(MP4)
        sessions.SessionHandlers.handle_image_upload(handler, SID)
        self.assertEqual(handler.send_json.call_args.args[0], 400)
        self.assertEqual(len(list((paths.UPLOADS_DIR / SID).iterdir())), count)

    def test_video_get_chunk_bounds_and_client_disconnect(self):
        status, item = self.upload(MP4 + b'x' * 150000)
        self.assertEqual(status, 201)
        path = paths.UPLOADS_DIR / SID / item['image_id']
        reads, writes = [], []
        class Reader:
            def __init__(self):
                self.file = path.open('rb')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.file.close()
            def fileno(self):
                return self.file.fileno()
            def seek(self, offset):
                return self.file.seek(offset)
            def read(self, size):
                if not 0 < size <= 64 * 1024:
                    raise AssertionError(size)
                reads.append(size)
                return self.file.read(size)
        handler = Mock()
        handler.server = self.board
        handler.headers = {}
        handler.command = 'GET'
        handler.wfile.write.side_effect = lambda chunk: writes.append(len(chunk))
        fake_path = Mock()
        fake_path.open.side_effect = lambda *args: Reader()
        match = uploads.UPLOADED_SERVABLE_PATH_RE.fullmatch(f'/api/sessions/{SID}/uploads/{path.name}')
        with patch.object(routes, 'uploaded_servable_path', return_value=fake_path):
            routes.get_uploaded_image(handler, '', match)
            self.assertEqual(sum(writes), path.stat().st_size)
            self.assertLessEqual(max(reads), 64 * 1024)
            self.assertLessEqual(max(writes), 64 * 1024)
            handler.wfile.write.side_effect = BrokenPipeError()
            routes.get_uploaded_image(handler, '', match)
            handler.command = 'HEAD'
            handler.wfile.write.reset_mock()
            routes.get_uploaded_image(handler, '', match)
            handler.wfile.write.assert_not_called()

    def test_64_mib_video_boundary_streamed_without_full_buffer(self):
        class GeneratedReader:
            def __init__(self):
                self.started = False
            def read(self, size):
                self.assert_size(size)
                if not self.started:
                    self.started = True
                    return MP4 + b'x' * (size - len(MP4))
                return b'x' * size
            @staticmethod
            def assert_size(size):
                if not 0 < size <= 64 * 1024:
                    raise AssertionError(size)
        handler = Mock()
        handler.server = self.board
        handler.valid_write_origin.return_value = True
        handler.headers = {'Content-Type': 'video/mp4', 'Content-Length': str(uploads.MAX_VIDEO_BYTES)}
        handler.rfile = GeneratedReader()
        with patch.object(sessions, 'process_uploaded_video', return_value={}):
            sessions.SessionHandlers.handle_image_upload(handler, SID)
        status, item = handler.send_json.call_args.args
        self.assertEqual(status, 201)
        self.assertEqual((paths.UPLOADS_DIR / SID / item['image_id']).stat().st_size, uploads.MAX_VIDEO_BYTES)
        handler.headers['Content-Length'] = str(uploads.MAX_VIDEO_BYTES + 1)
        handler.rfile = Mock()
        sessions.SessionHandlers.handle_image_upload(handler, SID)
        self.assertEqual(handler.send_json.call_args.args[0], 413)
        handler.rfile.read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
