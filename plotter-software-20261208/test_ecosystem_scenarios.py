"""Cross-system recovery and new camera features. No real USB, network or motors."""
import io
import json
from pathlib import Path
import queue
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
import wave

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent/'PROGRAM'))
from dwin_camera import PanelCamera,camera_rectangles,MAX_RECTS
from dwin_native import NativeDwinClient,PANEL_CAMERA,VIEW_CAMERA
from assistant import xiao_microphone as mic
from camera_ui import CameraWindow


def wait_thread(worker):
    worker.join(2)
    if worker.is_alive():raise AssertionError('Worker did not terminate')


class CameraThumbnailTests(unittest.TestCase):
    def test_colour_photo_is_covered_and_keeps_rgb_order(self):
        image=np.zeros((40,80,3),np.uint8);image[:,:40]=(0,0,255);image[:,40:]=(0,255,0)
        rectangles=camera_rectangles(image)
        canvas=np.zeros((278,420),np.uint16)
        for x0,y0,x1,y1,colour in rectangles:canvas[y0:y1+1,x0:x1+1]=colour
        self.assertEqual(canvas[139,80],0xf800)
        self.assertEqual(canvas[139,340],0x07e0)
        self.assertEqual(canvas[0,0],0)

    def test_noise_dark_light_portrait_and_tiny_budget_stay_in_bounds(self):
        rng=np.random.default_rng(42)
        for shape in ((40,80,3),(80,40,3),(16,600,3),(600,16,3)):
            for budget in (2,20,MAX_RECTS):
                with self.subTest(shape=shape,budget=budget):
                    rects=camera_rectangles(rng.integers(0,256,shape,np.uint8),budget)
                    self.assertLessEqual(len(rects),budget)
                    for x0,y0,x1,y1,c in rects:
                        self.assertTrue(0<=x0<=x1<420 and 0<=y0<=y1<278 and 0<=c<=65535)

    def test_failed_snapshot_reports_error_and_can_be_retried(self):
        publish=Mock();capture=Mock(side_effect=[OSError('offline'),[(0,0,1,1,0)]])
        camera=PanelCamera(publish,'.',capture_frame=capture)
        self.addCleanup(camera.close)
        for request in (1,2):
            self.assertTrue(camera.start(request,'session'));wait_thread(camera.worker);camera.pump('session')
        self.assertEqual(publish.call_args_list[0].args,(1,None))
        self.assertEqual(publish.call_args_list[1].args,(2,[(0,0,1,1,0)]))

    def test_cancel_new_board_new_sheet_and_close_discard_late_photo(self):
        for mode in ('cancel','board','sheet','close'):
            with self.subTest(mode=mode):
                release=threading.Event();publish=Mock()
                camera=PanelCamera(publish,'.',capture_frame=lambda: release.wait(1) or [])
                self.assertTrue(camera.start(9,('board1','sheet1')))
                self.assertFalse(camera.start(10,('board1','sheet1')))
                if mode=='cancel':camera.cancel()
                if mode=='close':camera.close()
                release.set();wait_thread(camera.worker)
                camera.pump(('board2','sheet1') if mode=='board' else
                            ('board1','sheet2') if mode=='sheet' else ('board1','sheet1'))
                publish.assert_not_called();camera.close()

    def test_camera_packet_and_validation_before_queueing(self):
        client=NativeDwinClient('tcp://127.0.0.1:8888',interactive=True)
        with patch.object(client,'_reply_panel') as send:
            client.panel_camera(7,[(0,0,419,277,0xf800)])
            kind,packet=send.call_args.args
            self.assertEqual(kind,PANEL_CAMERA)
            self.assertEqual(packet[:4],b'\0\0\0\7')
            self.assertEqual(packet[-2:],b'\xf8\0')
            for bad in ([],[(0,0,420,1,0)],[(2,0,1,1,0)],[(0,0,1,1,-1)],[(True,0,1,1,0)]):
                with self.subTest(bad=bad),self.assertRaises(ValueError):client.panel_camera(7,bad)

    def test_screen_camera_works_before_sheet_is_calibrated(self):
        from dwin_ui import NativeDwinWindow
        window=NativeDwinWindow.__new__(NativeDwinWindow)
        window.app=SimpleNamespace(data_dir=Path('.'),editor_snapshot=Mock(side_effect=AssertionError('No sheet needed')))
        window.panel_assistant=Mock();window.panel_camera=None
        bridge=Mock();bridge.panel_requests.return_value=[(3,VIEW_CAMERA,'')]
        bridge.snapshot.return_value=SimpleNamespace(boot_id=5,generation=9)
        with patch('dwin_camera.PanelCamera') as camera:
            NativeDwinWindow.service_assistant(window,bridge)
            camera.return_value.start.assert_called_once_with(3,(bridge,5,9))
        window.app.editor_snapshot.assert_not_called()


def wav_bytes(frames=8000,rate=16000,channels=1):
    output=io.BytesIO()
    with wave.open(output,'wb') as wav:
        wav.setnchannels(channels);wav.setsampwidth(2);wav.setframerate(rate)
        wav.writeframes(b'\x00\x01'*frames*channels)
    return output.getvalue()


def voice_service():
    return SimpleNamespace(_cancel=threading.Event(),_stop=Mock(),_lock=threading.Lock(),_recording=False,_publish=Mock())


class MicrophoneRecoveryTests(unittest.TestCase):
    def test_quiet_camera_speech_gets_gain_without_distorting_normal_audio(self):
        from assistant.voice import pcm_stats, prepare_wav

        rate = 16000
        samples = np.full(rate * 4, 24, dtype="<i2")
        samples[40:105] = 13500
        speech = np.rint(50 * np.sin(2 * np.pi * 500 * np.arange(rate // 2) / rate)).astype("<i2")
        for start in (rate, 2 * rate, 3 * rate):
            samples[start:start + len(speech)] += speech
        pcm = samples.tobytes()
        normalized = mic.normalize_recording(pcm, rate)
        self.assertEqual(len(normalized), len(pcm))
        self.assertGreater(pcm_stats(normalized)["rms"], 0.008)
        self.assertEqual(prepare_wav(normalized, rate)[1], ())
        loud = (speech * 200).tobytes()
        self.assertEqual(mic.normalize_recording(loud, rate), loud)

    def test_camera_startup_click_and_steady_noise_do_not_pass_as_speech(self):
        from assistant.voice import prepare_wav

        rate = 16000
        noise = np.random.default_rng(42).integers(-5, 6, rate, dtype="<i2")
        noise[40:105] = 13500
        normalized = mic.normalize_recording(noise.tobytes(), rate)
        with self.assertRaisesRegex(ValueError, "Не слышно речи"):
            prepare_wav(normalized, rate)

    def test_wav_contract_rejects_corruption_truncation_wrong_rate_short_and_large(self):
        self.assertEqual(mic.unpack_wav(wav_bytes())[1],16000)
        for raw in (b'junk',wav_bytes()[:-100],wav_bytes(rate=44100),wav_bytes(channels=2),wav_bytes(frames=10),b'x'*960045):
            with self.subTest(size=len(raw)),self.assertRaises(ValueError):mic.unpack_wav(raw)

    def test_network_is_used_without_claiming_usb_video_port(self):
        service=voice_service()
        with patch.object(mic,'discover_xiao',return_value=('camera.local',{'microphone':True})), \
             patch.object(mic,'wifi_capture',return_value=('ok',16000,())) as wifi, \
             patch.object(mic,'usb_capture') as usb:
            self.assertEqual(mic.capture(service)[0],'ok')
            wifi.assert_called_once();usb.assert_not_called()

    def test_microphone_uses_the_mounted_card_when_supported(self):
        status = {'microphone': True, 'audio_sd_api': 1, 'scan_sd_ready': True}
        service = voice_service()
        with patch.object(mic, 'discover_xiao', return_value=('camera.local', status)), \
             patch.object(mic, 'card_capture', return_value=(b'pcm', 16000, ())) as card:
            self.assertEqual(mic.capture(service)[0], b'pcm')
        card.assert_called_once_with(service, 'http://camera.local/capture')

    def test_card_recording_survives_a_lost_status_update(self):
        service = voice_service()
        service._stop.wait.side_effect = [False, False, True]
        recorder = Mock()
        raw = wav_bytes()
        recorder.state.side_effect = [{'state': 'recording'}, OSError('Wi-Fi lost'),
                                      {'state': 'recording', 'level': 300}, {'state': 'ready', 'bytes': len(raw)}]
        recorder.download.return_value = raw
        with patch.object(mic, 'CardMicrophone', return_value=recorder):
            self.assertEqual(mic.card_capture(service, 'http://camera/capture'), mic.unpack_wav(raw))
        self.assertEqual([call.args for call in recorder.state.call_args_list], [('start',), (), (), ('stop',)])
        self.assertFalse(service._recording)

    def test_audio_download_continues_at_the_last_byte_received(self):
        recording = mic.CardMicrophone('http://camera/capture')
        raw = wav_bytes()
        offsets = []

        def part(operation, *, offset, timeout):
            offsets.append(offset)
            response = Mock(headers={'X-Scan-Length': str(len(raw)), 'X-Scan-Offset': str(offset)})
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read1.side_effect = [raw[:48], b''] if offset == 0 else [raw[offset:]]
            return response

        with patch.object(recording, 'request', side_effect=part):
            self.assertEqual(recording.download(len(raw), threading.Event()), raw)
        self.assertEqual(offsets, [0, 48])

    def test_recording_failure_is_not_replayed_on_another_transport(self):
        with patch.object(mic,'discover_xiao',return_value=('camera.local',{'microphone':True})), \
             patch.object(mic,'wifi_capture',side_effect=OSError('lost after start')), \
             patch.object(mic,'usb_capture') as usb,self.assertRaises(OSError):
            mic.capture(voice_service())
        usb.assert_not_called()

    def test_usb_fallback_skips_unrelated_or_occupied_native_ports(self):
        ports=[SimpleNamespace(device=name,vid=0x303a,pid=0x1001) for name in ('COM1','COM2')]
        with patch.object(mic,'discover_xiao',side_effect=OSError('offline')), \
             patch.object(mic.list_ports,'comports',return_value=ports), \
             patch.object(mic,'usb_capture',side_effect=[mic.CameraUnavailable('not camera'),(b'pcm',16000,())]) as capture:
            self.assertEqual(mic.capture(voice_service())[0],b'pcm')
            self.assertEqual(capture.call_count,2)

    def test_a_new_remote_recording_is_never_cancelled_as_our_old_recording(self):
        service=voice_service();service._stop.wait.return_value=False
        replies=[{'id':1,'recording':True},{'id':2,'recording':True,'level':100}]
        seen=[]
        def open_request(request,**_):
            seen.append(request.full_url)
            response=Mock();response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
            response.read.return_value=json.dumps(replies.pop(0)).encode();return response
        with patch.object(mic,'urlopen',side_effect=open_request),self.assertRaisesRegex(ValueError,'сменилась'):
            mic.wifi_capture(service,'http://camera/capture')
        self.assertFalse(any('/cancel' in url or '/stop' in url for url in seen))
        self.assertFalse(service._recording)

    def test_cancel_before_start_never_opens_microphone(self):
        service=voice_service();service._cancel.set()
        with patch.object(mic,'urlopen') as call:
            self.assertEqual(mic.wifi_capture(service,'http://camera/capture')[0],b'')
        call.assert_not_called()

    def test_discovery_of_healthy_camera_never_opens_a_usb_port(self):
        from camera_client import discover_xiao
        with patch('camera_client.camera_status',return_value={'api_version':3}), \
             patch('serial.Serial',side_effect=AssertionError('USB must not be opened')):
            self.assertEqual(discover_xiao('saved-camera.local')[0],'saved-camera.local')


class SlowVoicePanelTests(unittest.TestCase):
    def test_transcription_stays_alive_for_minutes_without_changing_stage(self):
        from dwin_assistant import PanelAssistant,TRANSCRIBING
        from test_dwin_assistant import FakeVoice,snapshot
        updates=[]
        panel=PanelAssistant(lambda *args: updates.append(args),voice_factory=FakeVoice,assistant=Mock())
        self.addCleanup(panel.close)
        with patch('dwin_assistant.monotonic',return_value=0) as clock:
            panel.start_voice(2,snapshot())
            panel._voice_events.put(('state','Распознаю через Codex…'));panel.pump()
            for elapsed in (30,60,120,180,360):clock.return_value=elapsed;panel.pump()
        self.assertTrue(panel.busy)
        self.assertTrue(all(stage==TRANSCRIBING for _,stage,_ in updates[-5:]))


class CalibrationWorkflowTests(unittest.TestCase):
    def test_remembered_pen_reference_calculates_offset_after_head_moves(self):
        window=CameraWindow.__new__(CameraWindow)
        context={'connected':True,'busy':False,'position':(20.,30.),'revision':'origin1'}
        window.busy=False;window.get_context=lambda:dict(context);window.status=Mock()
        CameraWindow.remember_reference(window)
        context['position']=(35.,32.)
        window.image=np.zeros((100,100,3),np.uint8)
        window.corners=[(10,10),(90,10),(90,90),(10,90)]
        window.image_position=(35.,32.);window.image_revision='origin1'
        window.ref_width=Mock(get=lambda:'40');window.ref_height=Mock(get=lambda:'40')
        window.offset_x=Mock(get=lambda:'0');window.offset_y=Mock(get=lambda:'0')
        window.lens=None;window.calibration=None;window.metric_report=None
        window.number=lambda value,low,high:float(value.get())
        window.replace_tiles_allowed=lambda:True;window.clear_tiles=Mock();window.fail=Mock();window.calibration_status=Mock()
        CameraWindow.calibrate(window)
        window.fail.assert_not_called()
        np.testing.assert_allclose(window.calibration.local_points([(50,50)])[0],[-15,-2],atol=.001)
        context['revision']='origin2'
        before=window.calibration
        CameraWindow.calibrate(window)
        window.fail.assert_called_once();self.assertIs(window.calibration,before)

    def test_old_scan_survives_failure_before_first_new_tile(self):
        window=CameraWindow.__new__(CameraWindow)
        old=object();window.tiles=[];window.tile_pixel_count=0;window.tile_revision='new';window.tile_area=(40,30)
        window.offline_area=None;window._scan_previous=([(old,(1,2))],120,'old',(20,10),None)
        window._scan_received=0;window.tile_status=Mock()
        self.assertTrue(CameraWindow.restore_unstarted_scan(window))
        self.assertIs(window.tiles[0][0],old)
        self.assertEqual((window.tile_pixel_count,window.tile_revision),(120,'old'))
        self.assertFalse(CameraWindow.restore_unstarted_scan(window))

    def test_partial_new_scan_is_kept_instead_of_old_scan(self):
        window=CameraWindow.__new__(CameraWindow)
        window.tiles=['new-frame'];window._scan_received=1;window._scan_previous=('old',)
        self.assertFalse(CameraWindow.restore_unstarted_scan(window))
        self.assertEqual(window.tiles,['new-frame'])


class PaperSceneTests(unittest.TestCase):
    def test_rotated_paper_light_background_shadows_and_printed_frame(self):
        import cv2
        from camera_vision import detect_paper,ordered_quad
        for background,angle,shadow in ((30,0,False),(230,7,False),(120,-14,True),(40,23,False)):
            with self.subTest(background=background,angle=angle,shadow=shadow):
                image=np.full((500,600,3),background,np.uint8)
                corners=cv2.boxPoints(((300,250),(290,360),angle)).astype(np.int32)
                cv2.fillConvexPoly(image,corners,(249,249,249))
                cv2.rectangle(image,(245,190),(350,300),(0,0,0),3)
                if shadow:
                    illumination=np.linspace(.65,1.,image.shape[1])[None,:,None]
                    image=np.uint8(image*illumination)
                actual=detect_paper(image)
                expected=ordered_quad(corners)
                self.assertLess(np.max(np.linalg.norm(actual-expected,axis=1)),10)

    def test_inner_drawing_on_clipped_sheet_is_not_accepted_as_paper(self):
        import cv2
        from camera_vision import detect_paper
        image=np.full((400,500,3),245,np.uint8)
        cv2.rectangle(image,(90,70),(410,340),(0,0,0),4)
        with self.assertRaises(ValueError):detect_paper(image)

    def test_uniform_blank_glare_or_dark_frame_does_not_invent_a_sheet(self):
        from camera_vision import detect_paper
        for level in (0,128,255):
            with self.subTest(level=level),self.assertRaises(ValueError):
                detect_paper(np.full((400,500,3),level,np.uint8))


if __name__=='__main__':unittest.main()
