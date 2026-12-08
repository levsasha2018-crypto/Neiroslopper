"""Calibrate camera-to-pen position from a newly drawn, observed ink dot."""
from dataclasses import dataclass,replace
import math

import cv2
import numpy as np

from camera_vision import (PlanarCalibration,StoredTile,checked_image,scan_footprint,tile_image)


def offset_search_positions(area,calibration,mark):
    if len(mark)!=2 or not all(math.isfinite(v) for v in mark):
        raise ValueError('Нет координат точки калибровки.')
    if len(area)!=2 or not all(math.isfinite(v) and v>0 for v in area):
        raise ValueError('Нет рабочей области калибровки.')
    if any(not .3<=mark[i]<=area[i]-.3 for i in (0,1)):
        raise ValueError('Отступите от границы области хотя бы на 1 мм для точки калибровки.')
    center,half=scan_footprint(calibration)
    if min(half)<1:
        raise ValueError('Поле камеры слишком мало. Проверьте масштаб калибровки.')
    target=np.asarray(mark)-center
    # 9 overlapping views also handle an approximate initial camera offset.
    # Every proposed pose is inside the already checked machine workspace.
    positions=[]
    offsets=((0,0),(-.7,0),(.7,0),(0,-.7),(0,.7),(-.7,-.7),(.7,-.7),(-.7,.7),(.7,.7))
    for dx,dy in offsets:
        point=tuple(map(float,np.clip(target+half*(dx,dy),(0,0),area)))
        if not any(math.dist(point,previous)<.01 for previous in positions):positions.append(point)
    if len(positions)<2:
        raise ValueError('Нет места для двух контрольных кадров. Выберите точку ближе к середине области.')
    return positions


def new_dot(before, after, calibration, *, rectified=False, expected=None):
    """Return one new compact dark mark, in undistorted full-resolution pixels.

    None means no mark; multiple candidates are deliberately not guessed.
    """
    if not rectified:
        before, after = calibration.undistort(before), calibration.undistort(after)
    scale=min(1.,1400/max(after.shape[:2]))
    def gray(image):
        image=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
        return cv2.resize(image,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA).astype(np.float32)
    a,b=gray(before),gray(after)
    sigma=max(8,min(a.shape)/35)
    a=np.clip(a*180/np.maximum(cv2.GaussianBlur(a,(0,0),sigma),24),0,255)
    b=np.clip(b*180/np.maximum(cv2.GaussianBlur(b,(0,0),sigma),24),0,255)
    # Compensate a small repeat-position error from existing scene texture.
    shift,response=cv2.phaseCorrelate(a-a.mean(),b-b.mean())
    if response>.6 and math.hypot(*shift)<=8:
        a=cv2.warpAffine(a,np.float32([[1,0,shift[0]],[0,1,shift[1]]]),
                         (a.shape[1],a.shape[0]),borderMode=cv2.BORDER_REPLICATE)
    difference=a-b
    median=float(np.median(difference))
    noise=float(np.median(np.abs(difference-median)))
    mask=np.uint8((difference-median>max(22.,noise*8))&(b<158))*255
    border=max(3,round(min(mask.shape)*.015))
    mask[:border]=mask[-border:]=0;mask[:,:border]=mask[:,-border:]=0
    count,labels,stats,centers=cv2.connectedComponentsWithStats(mask,8)
    candidates=[]
    for index in range(1,count):
        x,y,w,h,area=stats[index]
        if area<3 or area/(w*h)<.18:continue
        box=calibration.local_points(np.float32([[x,y],[x+w,y],[x+w,y+h],[x,y+h]])/scale)
        width,height=np.linalg.norm(box[1]-box[0]),np.linalg.norm(box[3]-box[0])
        if not .04<=min(width,height) or max(width,height)>1.8 or max(width,height)/min(width,height)>4:
            continue
        if abs(cv2.contourArea(box))>2.0:continue
        pixel = tuple(map(float, centers[index] / scale))
        if expected is not None and math.dist(calibration.local_points([pixel])[0], expected) > 1.5:
            continue
        candidates.append(pixel)
    if len(candidates)>1:
        raise ValueError('В кадре несколько новых меток; смещение не выбрано наугад.')
    return candidates[0] if candidates else None


@dataclass(frozen=True)
class OffsetResult:
    calibration: PlanarCalibration
    correction_mm: tuple
    observations: int
    spread_mm: float


def solve_offset(calibration,mark,observations):
    if len(observations)<2:
        raise ValueError('Точку не удалось уверенно увидеть из двух положений. Выберите чистое место ближе к середине, проверьте резкость и ручку.')
    estimates=[]
    for pixel,position in observations:
        estimates.append(calibration.world_points([pixel],position)[0])
    estimates=np.asarray(estimates,np.float64)
    center=np.median(estimates,axis=0)
    errors=np.linalg.norm(estimates-center,axis=1)
    if calibration.approximate and len(observations) >= 5 and .13 < errors.max() < 7:
        image = np.asarray([pixel for pixel, _ in observations])
        target = np.asarray(mark) - np.asarray([position for _, position in observations])
        nominal = np.asarray(calibration.pixel_to_local)[:2, :2]
        fit, mask = cv2.estimateAffine2D(image, target, method=cv2.RANSAC, ransacReprojThreshold=.25)
        if fit is not None and mask.sum() >= max(5, len(observations) - 1):
            inliers = mask.ravel().astype(bool)
            correction = fit[:, :2] @ np.linalg.inv(nominal)
            projected = image[inliers] @ fit[:, :2].T + fit[:, 2]
            residual = np.max(np.linalg.norm(projected - target[inliers], axis=1))
            if residual <= .25 and np.linalg.norm(correction - np.eye(2), ord=2) < .20:
                refined = replace(calibration, pixel_to_local=np.vstack((fit, (0., 0., 1.))))
                center_pixel = (np.asarray(calibration.resolution) - 1) / 2
                shift = refined.local_points([center_pixel])[0] - calibration.local_points([center_pixel])[0]
                return OffsetResult(refined, tuple(map(float, shift)), int(mask.sum()), float(residual))
    if not np.isfinite(estimates).all() or errors.max()>.35:
        raise ValueError('Наблюдения точки расходятся больше чем на 0,35 мм. Проверьте фокус, люфт и калибровку масштаба.')
    if max(math.dist(a[1],b[1]) for a in observations for b in observations)<1:
        raise ValueError('Точка снята с одной позиции; нужен независимый контроль после перемещения.')
    correction=np.asarray(mark,np.float64)-center
    transform=np.array([[1.,0,correction[0]],[0,1.,correction[1]],[0,0,1.]])
    result=replace(calibration,pixel_to_local=transform@calibration.pixel_to_local)
    return OffsetResult(result,tuple(map(float,correction)),len(observations),float(errors.max()))


class CameraOffsetJob:
    """Runs entirely in the existing motion worker; never calls Tk or moves itself."""
    def __init__(self,url,calibration,mark,area,*,capture_bytes=None):
        from camera_client import capture_bytes as capture
        self.url=url;self.calibration=calibration;self.initial_calibration=calibration;self.mark=tuple(mark)
        self.area=tuple(area)
        self.positions=offset_search_positions(area,calibration,mark) if calibration is not None else []
        self.capture_bytes=capture_bytes or (lambda:capture(self.url))
        self.baselines={};self.baseline_positions={};self.observations=[];self.result=None;self.error='';self.ambiguous=False
        self.confirmed=False;self.final_image=None;self.final_position=None

    def frame(self):
        from camera_client import decode_image
        raw=self.capture_bytes();image=decode_image(raw);self.calibration.check(image)
        return raw,image

    def preflight(self):
        from camera_client import decode_image
        from camera_vision import measured_field_calibration

        image = decode_image(self.capture_bytes())
        resolution = image.shape[1::-1]
        old = self.calibration
        if old is None:
            self.calibration = measured_field_calibration(image, (63., 34.), (26.34, 16.13))
        elif resolution != old.resolution:
            if not math.isclose(resolution[0] / resolution[1], old.resolution[0] / old.resolution[1], rel_tol=.01):
                raise ValueError("Камера сменила формат кадра. Выберите HD или Full HD.")
            resize = np.diag([(a - 1) / (b - 1) for a, b in zip(resolution, old.resolution)] + [1.])
            lens = resize @ old.camera_matrix if old.camera_matrix is not None else None
            self.calibration = replace(old, resolution=resolution, camera_matrix=lens,
                                       pixel_to_local=old.pixel_to_local @ np.linalg.inv(resize))
        self.calibration.check(image)
        self.positions = offset_search_positions(self.area, self.calibration, self.mark)

    def capture(self,phase,index,position):
        raw,image=self.frame()
        if phase=='verify':
            self.verify(image, position)
        elif phase=='before':
            self.baselines[index]=StoredTile(raw,self.calibration.resolution)
            self.baseline_positions[index] = tuple(position)
        else:
            try:pixel=new_dot(tile_image(self.baselines[index]),image,self.calibration)
            except ValueError:
                self.ambiguous=True;return
            if pixel is not None:self.observations.append((pixel,tuple(position)))

    def verify(self, image, position):
        calibration = self.result.calibration
        transform = calibration.pixel_to_local
        inverse = np.linalg.inv(transform)
        expected = np.asarray(self.mark) - position
        patch = np.float32([expected + offset for offset in ((-2, -2), (-2, 2), (2, -2), (2, 2))])
        width, height = calibration.resolution
        for index, previous in sorted(self.baseline_positions.items(), key=lambda item: math.dist(item[1], position)):
            delta = np.asarray(previous) - position
            pixels = cv2.perspectiveTransform((patch - delta).reshape(-1, 1, 2), inverse).reshape(-1, 2)
            if not np.all((pixels >= 2) & (pixels < (width - 2, height - 2))):
                continue
            translation = np.eye(3)
            translation[:2, 2] = delta
            previous_image = calibration.undistort(tile_image(self.baselines[index]))
            before = cv2.warpPerspective(previous_image, inverse @ translation @ transform,
                                         calibration.resolution, borderValue=(255, 255, 255))
            try:
                pixel = new_dot(before, calibration.undistort(image), calibration, rectified=True, expected=expected)
            except ValueError as exc:
                self.error = str(exc)
                return
            if pixel is not None and math.dist(calibration.world_points([pixel], position)[0], self.mark) <= .5:
                self.final_image = image
                self.final_position = tuple(position)
                self.confirmed = True
                return
        self.error = "Контрольный кадр не подтвердил точку в пределах 0,5 мм. Старое смещение сохранено."

    def finish(self):
        try:
            if self.ambiguous:raise ValueError('Обнаружены неоднозначные новые пятна. Старое смещение сохранено; повторите на чистом листе при неподвижном освещении.')
            self.result=solve_offset(self.calibration,self.mark,self.observations)
            w,h=self.calibration.resolution
            center=self.result.calibration.local_points([[(w-1)/2,(h-1)/2]])[0]
            target=tuple(map(float,np.asarray(self.mark)-center))
            if not all(0<=target[i]<=self.area[i] for i in (0,1)):
                raise ValueError('Камера не может встать центром над этой точкой без выхода за ход. Выберите точку ближе к середине; старое смещение сохранено.')
            return target
        except ValueError as exc:self.result=None;self.error=str(exc)

    def close(self):
        for frame in self.baselines.values():
            try:frame._folder.cleanup()
            except OSError:pass
        self.baselines.clear()
        self.baseline_positions.clear()
