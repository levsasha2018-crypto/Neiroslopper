"""Photograph a synthetic table through the moving camera and process real tiles.

These tests verify geometry/data handling, not mechanics or optical accuracy.
"""
from pathlib import Path
import math
import json
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent/'PROGRAM'))
from camera_vision import (PlanarCalibration,assemble_mosaic,calibrate_plane,covered_quad,
    detect_paper,fit_scan_dpi,ordered_quad,paper_metrics,rectify_document,scan_bounds,scan_plan,center_sketch)
from camera_ui import CameraWindow
from geometry import Sheet


def moving_camera_scene():
    area=(180.,130.)
    calibration=PlanarCalibration((160,120),np.array([[.5,0,10],[0,.5,-75],[0,0,1.]]),(80.,60.))
    paper=cv2.boxPoints(((91.,62.),(105.,69.),7.)).astype(np.float32)
    source=np.full((521,721,3),55,np.uint8)
    cv2.fillConvexPoly(source,np.int32(np.rint(paper*4)),(242,242,242))
    cv2.putText(source,'Scan 2026',(230,222),cv2.FONT_HERSHEY_SIMPLEX,.7,(30,30,30),1,cv2.LINE_AA)
    cv2.line(source,(225,270),(520,270),(90,70,10),2)
    yy,xx=np.mgrid[:120,:160].astype(np.float32)
    local=calibration.local_points(np.column_stack((xx.ravel(),yy.ravel()))).reshape(120,160,2)
    positions=scan_plan(area,calibration,.35)
    tiles=[]
    for position in positions:
        world=local+position
        frame=cv2.remap(source,(world[:,:,0]*4).astype(np.float32),
                        (world[:,:,1]*4).astype(np.float32),cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT,borderValue=(55,55,55))
        tiles.append((frame,position))
    mosaic,coverage,mask=assemble_mosaic(tiles,calibration,area,101.6,return_mask=True)
    return area,calibration,paper,positions,tiles,mosaic,coverage,mask


class DocumentScanScenarios(unittest.TestCase):
    def test_follow_paper_recovers_after_a_frame_misses_the_edge(self):
        from camera_border import BorderWalk, visible_edges

        area, calibration, paper, _, _, _, _, _ = moving_camera_scene()
        source = np.full((521, 721, 3), 46, np.uint8)
        cv2.fillConvexPoly(source, np.int32(np.rint(paper * 4)), (224, 224, 224))
        cv2.line(source, (260, 167), (560, 167), (175, 175, 175), 6)
        yy, xx = np.mgrid[:120, :160].astype(np.float32)
        local = calibration.local_points(np.column_stack((xx.ravel(), yy.ravel()))).reshape(120, 160, 2)

        def find(position):
            world = local + position
            image = cv2.remap(source, (world[:, :, 0] * 4).astype(np.float32),
                              (world[:, :, 1] * 4).astype(np.float32), cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_CONSTANT, borderValue=(46, 46, 46))
            return visible_edges(image, calibration, position)

        job = BorderWalk(None, None, calibration, 1500)
        current = (90., 110.)
        dropped = 0

        def visit(position):
            nonlocal dropped
            self.assertTrue(Sheet(*area).contains(position))
            if dropped == 0 and 'Обхожу' in job.status:
                dropped += 1
                return []
            return find(position)

        job.trace(area, current, visit, find(current))
        self.assertEqual(dropped, 1)
        np.testing.assert_allclose(job.corners, ordered_quad(paper), atol=2.)

    def test_still_scan_only_uses_frame_inside_the_confirmed_stop(self):
        from camera_sd_scan import CardLine, locate_frames

        line = CardLine(((10., 20.),), 40., 5., [(5.4, (10., 20.))], 5.8)
        frames = [(4.99, 1, None), (5.18, 2, None), (5.46, 3, None), (5.8, 4, None)]
        located, missed = locate_frames(frames, [line], (1280, 720), (0., 0., .02))
        self.assertEqual(missed, 0)
        self.assertEqual([(frame.sequence, point) for frame, point in located], [(3, (10., 20.))])

    def test_codex_can_add_first_stroke_in_pixels_of_cropped_photo(self):
        from assistant.codex_assistant import consult_chat
        from scanned_sheet import ScannedSheet

        _, raster = cv2.imencode('.jpg', np.full((201, 101, 3), 255, np.uint8))
        scan = ScannedSheet(raster.tobytes(), (50., 100.), ((10., 20.), (60., 20.),
                                                        (60., 120.), (10., 120.)), None)
        state = {'editor_paths': [], 'sheet_width': 100, 'sheet_height': 160, 'scanned_sheet': scan}
        answer = {'kind': 'append', 'explanation': 'Добавил линию.', 'coordinate_space': 'image_pixels',
                  'paths': ['M 10 20 L 90 100']}
        with patch('assistant.cloud_backend.generate', return_value=json.dumps(answer)) as generate:
            result = consult_chat('Подчеркни строку', lambda _: None, editor_state=state)
            self.assertEqual(result['added_paths'], [[(15., 30.), (55., 70.)]])
            self.assertIn('coordinate_space', generate.call_args.kwargs['output_schema']['required'])
            self.assertEqual(scan.context()['image_size_px'], (101, 201))
            answer['paths'] = ['M 20 20 L 110 100']
            generate.return_value = json.dumps(answer)
            with self.assertRaises(ValueError):
                consult_chat('Подчеркни строку', lambda _: None, editor_state=state)

    def test_codex_point_location_uses_rotated_scan_and_machine_axes(self):
        from assistant.codex_assistant import consult_chat
        from geometry import Axes
        from scanned_sheet import ScannedSheet

        _, raster = cv2.imencode('.jpg', np.full((201, 101, 3), 255, np.uint8))
        placement = (1, True, Sheet(100, 160), Axes(swap=True, right_sign=-1), (2, (200., -20.)))
        scan = ScannedSheet(raster.tobytes(), (50., 100.), ((30, 20), (70, 30), (50, 110), (10, 100)), placement)
        state = {'scanned_sheet': scan}
        answer = {'kind': 'locate', 'explanation': 'Центр точки.', 'coordinate_space': 'image_pixels',
                  'point_px': [50, 100], 'paths': []}
        with patch('assistant.cloud_backend.generate', return_value=json.dumps(answer)) as generate:
            result = consult_chat('Координаты точки?', lambda _: None, editor_state=state)
            self.assertIn('X=40.00 мм, Y=65.00 мм', result['answer'])
            self.assertIn('MKS X=265.00 мм, Y=-60.00 мм', result['answer'])
            self.assertEqual(result['actions'], ())
            answer['point_px'] = [101, 100]
            generate.return_value = json.dumps(answer)
            with self.assertRaisesRegex(ValueError, 'внутри приложенного скана'):
                consult_chat('Координаты точки?', lambda _: None, editor_state=state)

    def test_fifty_mm_camera_finds_a4_only_after_a_full_workspace_scan(self):
        area = (420., 380.)
        calibration = PlanarCalibration((151, 151),
            np.array([[1 / 3, 0, -25], [0, 1 / 3, -25], [0, 0, 1]]), (50., 50.))
        paper = cv2.boxPoints(((215., 180.), (297., 210.), 8.)).astype(np.float32)
        pixels_per_mm = 3
        source = np.full((1141, 1261, 3), 67, np.uint8)
        cv2.fillConvexPoly(source, np.int32(np.rint(paper * pixels_per_mm)), (243, 243, 243))
        positions = scan_plan(area, calibration)
        frames = []
        for x, y in positions:
            roi = cv2.getRectSubPix(source, (151, 151), (x * pixels_per_mm, y * pixels_per_mm))
            frames.append((roi, (x, y)))
        self.assertGreater(len(frames), 64)
        with self.assertRaises(ValueError):
            detect_paper(frames[0][0])
        image, coverage, mask = assemble_mosaic(frames, calibration, area, 76.2, return_mask=True)
        self.assertGreater(coverage, .999)
        corners = detect_paper(image, mask)
        size = image.shape[1], image.shape[0]
        mapping = PlanarCalibration(size, np.diag([area[0] / (size[0] - 1), area[1] / (size[1] - 1), 1]), area)
        actual = np.asarray(paper_metrics(corners, mapping)["corners_mm"])
        self.assertLess(float(np.max(np.linalg.norm(actual - ordered_quad(paper), axis=1))), 2.)

    def test_offset_camera_scans_reachable_region_without_exceeding_travel(self):
        area,calibration,paper,positions,tiles,mosaic,coverage,mask=moving_camera_scene()
        self.assertLess(coverage,1.)
        self.assertGreater(coverage,.65)
        for point in positions:self.assertTrue(Sheet(*area).contains(point))
        left,top,right,bottom=scan_bounds(area,calibration)
        self.assertGreater(left,0);self.assertLess(bottom,area[1])
        self.assertLess(right-left,area[0]);self.assertGreater(len(positions),4)
        self.assertTrue(np.all(mosaic[~mask]==(220,0,220)))
        corners=detect_paper(mosaic,mask)
        mapping=PlanarCalibration((mosaic.shape[1],mosaic.shape[0]),
            np.diag([area[0]/(mosaic.shape[1]-1),area[1]/(mosaic.shape[0]-1),1]),area)
        metrics=paper_metrics(corners,mapping)
        actual=np.array(metrics['corners_mm'])
        self.assertLess(np.max(np.linalg.norm(actual-ordered_quad(paper),axis=1)),1.8)
        self.assertAlmostEqual(metrics['width_mm'],105,delta=2)
        self.assertAlmostEqual(metrics['height_mm'],69,delta=2)
        self.assertTrue(covered_quad(corners,mask))
        paths=[[(0.,0.),(45.,0.),(45.,20.),(0.,20.),(0.,0.)]]
        placed=center_sketch(paths,Sheet(*area),actual)
        self.assertAlmostEqual(math.dist(placed[0][0],placed[0][1]),45,places=4)
        self.assertGreater(placed[0][1][1],placed[0][0][1])
        document=rectify_document(mosaic,corners,(105,69),dpi=100)
        self.assertEqual(document.shape[:2],(272,413))

    def test_hole_inside_document_blocks_it_even_when_global_coverage_is_high(self):
        coverage=np.ones((400,500),bool);coverage[200,250]=False
        self.assertGreater(coverage.mean(),.999)
        corners=[(100,80),(400,80),(400,320),(100,320)]
        self.assertFalse(covered_quad(corners,coverage))
        coverage[200,250]=True;coverage[:15]=False
        self.assertTrue(covered_quad(corners,coverage))

    def test_unknown_strip_cannot_be_mistaken_for_the_paper_edge(self):
        image=np.full((400,500,3),40,np.uint8)
        cv2.rectangle(image,(100,80),(400,320),(245,245,245),-1)
        mask=np.ones(image.shape[:2],bool);mask[:,240:280]=False
        image[~mask]=(220,0,220)
        with self.assertRaises(ValueError):detect_paper(image,mask)
        with self.assertRaises(ValueError):detect_paper(image,np.ones((20,20),bool))

    def test_two_similar_pages_require_selecting_the_intended_one(self):
        image=np.full((500,800,3),40,np.uint8)
        cv2.rectangle(image,(35,65),(360,435),(245,245,245),-1)
        cv2.rectangle(image,(435,65),(760,435),(245,245,245),-1)
        with self.assertRaisesRegex(ValueError,'несколько'):detect_paper(image)

    def test_missing_context_around_an_ink_frame_is_not_used_as_dark_background(self):
        image=np.full((400,500,3),245,np.uint8)
        cv2.rectangle(image,(100,80),(400,320),(0,0,0),10)
        mask=np.zeros(image.shape[:2],bool);mask[70:331,90:411]=True
        image[~mask]=(220,0,220)
        with self.assertRaises(ValueError):detect_paper(image,mask)

    def test_printed_rectangle_on_a_page_cut_by_frame_is_rejected(self):
        for thickness in (1,4,10,18):
            with self.subTest(thickness=thickness):
                image=np.full((400,500,3),245,np.uint8)
                cv2.rectangle(image,(90,70),(410,340),(0,0,0),thickness)
                with self.assertRaises(ValueError):detect_paper(image)

    def test_rotated_or_mirrored_camera_calibration_keeps_machine_axis_labels(self):
        image=np.zeros((180,200,3),np.uint8)
        for pixels in ([[25,140],[25,40],[175,40],[175,140]],
                       [[175,40],[25,40],[25,140],[175,140]]):
            with self.subTest(pixels=pixels):
                calibration=calibrate_plane(image,pixels,(40.,60.),(12.,-8.),preserve_order=True)
                expected=np.array([[-8.,-38.],[32.,-38.],[32.,22.],[-8.,22.]])
                np.testing.assert_allclose(calibration.local_points(pixels),expected,atol=.001)
        with self.assertRaises(ValueError):
            calibrate_plane(image,[(10,10),(190,160),(190,10),(10,160)],(40,60),preserve_order=True)

    def test_scan_dpi_fits_large_machine_before_motors_are_started(self):
        for area in ((500,500),(600,1000),(210,297),(40,30)):
            dpi=fit_scan_dpi(area,300)
            pixels=math.prod(round(v/25.4*dpi) for v in area)
            self.assertLessEqual(pixels,15_000_000)
            self.assertGreaterEqual(dpi,50)
        self.assertEqual(fit_scan_dpi((210,297),300),300)
        self.assertLess(fit_scan_dpi((500,500),300),300)
        with self.assertRaises(ValueError):fit_scan_dpi((3000,3000),300)

    def test_camera_completely_outside_workspace_does_not_get_a_motion_plan(self):
        calibration=PlanarCalibration((160,120),np.array([[.5,0,1000],[0,.5,1000],[0,0,1.]]),(80,60))
        with self.assertRaises(ValueError):scan_plan((180,130),calibration)

    def test_failing_camera_control_does_not_discard_existing_tiles(self):
        window=CameraWindow.__new__(CameraWindow)
        window.busy=False;window.capture_url=Mock(get=lambda:'http://camera/capture')
        window.replace_tiles_allowed=lambda:True;window.clear_tiles=Mock()
        window.work=Mock();window.fail=Mock()
        window.calibration_file=None;window.tiles=[];window.calibration_status=Mock()
        CameraWindow.set_camera(window,focus=1)
        window.work.assert_called_once();window.clear_tiles.assert_not_called()

    def test_imported_tiles_keep_separate_calibration(self):
        window = CameraWindow.__new__(CameraWindow)
        window.busy = False
        window.replace_tiles_allowed = lambda: True
        window.root = None
        window.tile_status = Mock()
        live = PlanarCalibration((20, 20), np.eye(3), (30, 30))
        archived = PlanarCalibration((20, 20), np.diag([2., 2., 1.]), (60, 60))
        frames = [(np.zeros((20, 20, 3), np.uint8), (2, 4))]
        window.work = lambda calculate, apply: apply(calculate())
        for current in (live, None):
            window.calibration = current
            with patch('camera_ui.filedialog.askopenfilename', return_value='tiles.json'), \
                    patch('camera_vision.load_tiles', return_value=(list(frames), archived, (80, 60))):
                window.open_tiles()
            self.assertIs(window.calibration, current)
            self.assertIs(window.tile_calibration, archived)
            self.assertIsNone(window.tile_revision)
            window.remove_tile()
            self.assertEqual(window.tile_pixel_count, 0)

    def test_changing_focus_invalidates_automatic_calibration_before_camera_reply(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CameraWindow.__new__(CameraWindow)
            window.calibration_file = Path(folder) / 'camera-calibration.json'
            window.calibration = PlanarCalibration((20, 20), np.eye(3), (30, 30))
            window.calibration.save(window.calibration_file)
            window.tiles = []
            window.calibration_status = Mock()
            window.busy = False
            window.capture_url = Mock(get=lambda: 'http://camera/capture')
            window.work = Mock()  # No reply is applied to the camera window.
            window.set_camera(focus=1)
            window.work.assert_called_once()
            self.assertTrue(window.calibration_file.exists())
            self.assertIsNone(window.calibration)
            reopened = CameraWindow.__new__(CameraWindow)
            reopened.calibration_file = window.calibration_file
            reopened.calibration = None
            reopened.calibration_status = Mock()
            reopened.load_saved_calibration()
            self.assertIsNone(reopened.calibration)


if __name__=='__main__':unittest.main()
