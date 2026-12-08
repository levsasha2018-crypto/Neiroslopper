"""New-ink registration, offset persistence, cancellation and real controller flow."""
from pathlib import Path
import math
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
import cv2
import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent/'PROGRAM'))
from camera_offset import CameraOffsetJob,new_dot,offset_search_positions,solve_offset
from camera_vision import PlanarCalibration,calibration_residual
from camera_ui import CameraWindow
from controller import Controller,Cancelled
from geometry import Axes,Sheet
from pen_lift import PenLiftSettings


def calibration():
    return PlanarCalibration((400,300),np.array([[.125,0,-25],[0,.125,-18.75],[0,0,1.]]),(50,37.5))


class DotVisionTests(unittest.TestCase):
    def test_new_dot_is_distinguished_from_existing_print(self):
        c=calibration();before=np.full((300,400,3),235,np.uint8)
        cv2.putText(before,'Test',(15,85),cv2.FONT_HERSHEY_SIMPLEX,1.,(20,20,20),2)
        after=before.copy();cv2.circle(after,(235,170),3,(15,15,15),-1)
        pixel=new_dot(before,after,c)
        np.testing.assert_allclose(pixel,(235,170),atol=.7)
        self.assertIsNone(new_dot(before,before.copy(),c))

    def test_exposure_change_alone_is_not_an_ink_dot(self):
        before=np.full((300,400,3),235,np.uint8)
        cv2.rectangle(before,(30,40),(155,125),(40,40,40),2)
        after=np.uint8(before.astype(float)*.8)
        self.assertIsNone(new_dot(before,after,calibration()))

    def test_two_new_dots_are_not_resolved_by_choosing_the_largest(self):
        before=np.full((300,400,3),235,np.uint8);after=before.copy()
        for xy in ((140,140),(270,170)):cv2.circle(after,xy,3,(10,10,10),-1)
        with self.assertRaisesRegex(ValueError,'несколько'):new_dot(before,after,calibration())

    def test_single_view_repeated_pose_or_inconsistent_views_do_not_change_calibration(self):
        c=calibration()
        for observations in ([((200,150),(50,50))],
                             [((200,150),(50,50)),((200,150),(50,50))],
                             [((200,150),(50,50)),((200,150),(55,50))]):
            with self.subTest(observations=observations),self.assertRaises(ValueError):
                solve_offset(c,(50,50),observations)
        np.testing.assert_allclose(c.pixel_to_local,calibration().pixel_to_local)

    def test_translation_is_corrected_without_changing_scale_rotation_or_lens(self):
        c=calibration();mark=(80,65)
        observations=[((104,214),(80,65)),((144,174),(75,70))]
        # Both observations refer to the same world point (68,73).
        result=solve_offset(c,mark,observations)
        np.testing.assert_allclose(result.correction_mm,(12,-8),atol=.001)
        np.testing.assert_allclose(result.calibration.pixel_to_local[:2,:2],c.pixel_to_local[:2,:2])
        for pixel,pose in observations:
            np.testing.assert_allclose(result.calibration.world_points([pixel],pose)[0],mark,atol=.001)

    def test_search_is_clipped_to_workspace_and_mark_requires_edge_clearance(self):
        for mark in ((1,1),(80,65),(149,119)):
            poses=offset_search_positions((150,120),calibration(),mark)
            self.assertGreaterEqual(len(poses),2);self.assertLessEqual(len(poses),9)
            self.assertTrue(all(Sheet(150,120).contains(p) for p in poses))
        with self.assertRaises(ValueError):offset_search_positions((150,120),calibration(),(0,0))

    def test_reference_verification_detects_real_position_error(self):
        c=calibration();center=np.array((80.,65.));size=(20.,10.);pose=np.array((85.,60.))
        world=center+np.array([[-10,-5],[10,-5],[10,5],[-10,5]])
        inverse=np.linalg.inv(c.pixel_to_local)
        points=cv2.perspectiveTransform(np.float32(world-pose).reshape(-1,1,2),inverse).reshape(-1,2)
        self.assertLess(calibration_residual(c,points,pose,center,size)['max_error_mm'],.001)
        self.assertGreater(calibration_residual(c,points,pose+(1,0),center,size)['max_error_mm'],.99)

    def test_new_offset_that_cannot_center_on_an_edge_mark_is_not_applied(self):
        job=CameraOffsetJob('http://camera/capture',calibration(),(1,65),(150,120))
        job.observations=[((104,214),(1,65)),((64,214),(6,65))]
        self.assertIsNone(job.finish());self.assertIsNone(job.result)
        self.assertIn('ближе к середине',job.error)

    def test_control_photo_without_the_dot_does_not_confirm_offset(self):
        image = np.full((300, 400, 3), 235, np.uint8)
        raw = cv2.imencode(".jpg", image)[1].tobytes()
        job = CameraOffsetJob("http://camera/capture", calibration(), (80, 65), (150, 120),
                              capture_bytes=lambda: raw)
        self.addCleanup(job.close)
        job.capture("before", 0, (80., 65.))
        job.observations = [((104, 214), (80, 65)), ((144, 174), (75, 70))]
        target = job.finish()
        job.capture("verify", 0, target)
        self.assertFalse(job.confirmed)
        self.assertIn("не подтвердил точку", job.error)


class OffsetControllerTests(unittest.TestCase):
    def setUp(self):
        self.machine=Controller(start_worker=False)
        self.pen=PenLiftSettings(True,False,True,50,50,True,True)
        self.params={'axes':Axes(),'pen':self.pen.as_dict()}
        with patch('controller.SerialTrace',return_value=Mock()):
            self.machine.execute('connect',dict(self.params,port='DEMO'))
        self.addCleanup(self.machine.disconnect)
        self.machine.execute('zero',self.params)
        self.machine.execute('jog',dict(self.params,delta=(100,0),feed=900))
        self.machine.execute('jog',dict(self.params,delta=(50,0),feed=900))
        self.machine.execute('jog',dict(self.params,delta=(0,100),feed=900))
        self.machine.execute('jog',dict(self.params,delta=(0,20),feed=900))
        self.machine.execute('corner',self.params)
        self.machine.execute('jog',dict(self.params,delta=(-70,-55),feed=900))
        self.wire=self.machine.session.wire;self.start=len(self.wire.ink_moves)

    def render(self):
        c=calibration();true_center=(12.,-8.)
        image=np.full((300,400,3),235,np.uint8)
        stamped=any(down for _,down in self.wire.ink_moves[self.start:])
        if stamped:
            mark=np.array((80.,65.))
            local=mark-np.asarray(self.wire.position)-true_center
            point=c.local_points([(0,0)])[0] # local pixel origin for nominal calibration
            pixel=np.rint((local-point)/.125).astype(int)
            cv2.circle(image,tuple(pixel),3,(10,10,10),-1)
        return cv2.imencode('.jpg',image)[1].tobytes()

    def job(self,**kwargs):
        return CameraOffsetJob('http://camera/capture?scan=1',calibration(),(80.,65.),(150,120),
                               capture_bytes=kwargs.get('capture_bytes',self.render))

    def run_job(self,job):
        params=dict(self.params,points=job.positions,mark_position=job.mark,capture=job.capture,
                    finish=job.finish,cleanup=job.close,preflight=job.preflight,feed=900)
        with patch.object(self.machine.cancelled,'wait',return_value=False):
            self.machine.execute('camera_offset',params)

    def test_full_baselines_stamp_search_and_offset_use_actual_controller_commands(self):
        job=self.job();self.run_job(job)
        self.assertEqual(job.error,'');self.assertIsNotNone(job.result)
        np.testing.assert_allclose(job.result.correction_mm,(12,-8),atol=.15)
        def point(command):return tuple(float(re.search(axis+r'(-?[\d.]+)',command)[1]) for axis in 'XY')
        down=[point(command) for command,ink in self.wire.ink_moves[self.start:] if ink]
        self.assertGreater(len(down),1)
        self.assertTrue(all(math.dist(point,(80,65))<=.16 for point in down))
        self.assertTrue(all(Sheet(150,120).contains(point(command)) for command,_ in self.wire.ink_moves[self.start:]))
        self.assertTrue(self.wire.pen_down);self.assertFalse(self.wire.coil_on);self.assertEqual(job.baselines,{})
        self.assertTrue(job.confirmed);self.assertIsNotNone(job.final_image)
        np.testing.assert_allclose(job.final_position,(68.0625,73.0625),atol=.15)

    def test_bad_preflight_never_moves_or_puts_a_dot(self):
        job=self.job(capture_bytes=Mock(side_effect=OSError('camera offline')))
        with self.assertRaisesRegex(ValueError, "camera offline"):self.run_job(job)
        self.assertEqual(self.wire.ink_moves[self.start:],[])
        self.assertIsNone(job.result);self.assertEqual(job.baselines,{})

    def test_cancel_after_background_photos_never_puts_the_dot(self):
        job=self.job();capture=job.capture
        def cancel(phase,index,position):
            capture(phase,index,position)
            if index==len(job.positions)-1:self.machine.cancelled.set()
        job.capture=cancel
        with self.assertRaises(Cancelled):self.run_job(job)
        self.assertFalse(any(down for _,down in self.wire.ink_moves[self.start:]))
        self.assertIsNone(job.result);self.assertEqual(job.baselines,{})

    def test_missing_ink_returns_error_and_keeps_old_profile(self):
        raw=cv2.imencode('.jpg',np.full((300,400,3),235,np.uint8))[1].tobytes()
        job=self.job(capture_bytes=lambda:raw);self.run_job(job)
        self.assertIsNone(job.result);self.assertIn('двух положений',job.error)
        np.testing.assert_allclose(job.calibration.pixel_to_local,calibration().pixel_to_local)


class OffsetPersistenceTests(unittest.TestCase):
    def window(self,folder):
        window=CameraWindow.__new__(CameraWindow)
        old=calibration()
        result=solve_offset(old,(80,65),[((104,214),(80,65)),((144,174),(75,70))])
        window.offset_job=Mock(calibration=old,initial_calibration=old,result=result,error='',confirmed=True,
                               final_image=np.full((300,400,3),235,np.uint8),final_position=(68.0625,73.0625))
        window.offset_context={'revision':'current'};window.calibration=old
        window.calibration_file=Path(folder)/'camera-calibration.json'
        window.tiles=[];window.status=Mock();window.calibration_status=Mock()
        window.display_frame=Mock();window.render=Mock()
        return window,result

    def test_offset_is_persisted_atomically_and_loaded_as_the_same_mapping(self):
        with tempfile.TemporaryDirectory() as folder:
            window,result=self.window(folder)
            invalidated = window.calibration_invalidation_path()
            invalidated.touch()
            CameraWindow.finish_offset_calibration(window,{'revision':'current'})
            saved=PlanarCalibration.load(window.calibration_file)
            np.testing.assert_allclose(saved.pixel_to_local,result.calibration.pixel_to_local)
            self.assertIs(window.calibration,result.calibration)
            self.assertFalse(invalidated.exists())

    def test_late_result_from_previous_board_or_sheet_is_not_written(self):
        with tempfile.TemporaryDirectory() as folder:
            window,result=self.window(folder);old=window.calibration
            CameraWindow.finish_offset_calibration(window,{'revision':'different'})
            self.assertFalse(window.calibration_file.exists());self.assertIs(window.calibration,old)

    def test_offset_without_final_control_photo_is_not_written(self):
        with tempfile.TemporaryDirectory() as folder:
            window,result=self.window(folder);old=window.calibration
            window.offset_job.confirmed=False
            CameraWindow.finish_offset_calibration(window,{'revision':'current'})
            self.assertFalse(window.calibration_file.exists());self.assertIs(window.calibration,old)


if __name__=='__main__':unittest.main()
