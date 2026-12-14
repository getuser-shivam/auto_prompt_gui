import time
import logging

# Heavy imports moved to method scope to prevent startup hangs
logger = logging.getLogger(__name__)

class AntigravityVisualDetector:
    """Uses PIL to capture screen and look for Antigravity's Send/Stop buttons to determine state"""
    
    def __init__(self):
        self._last_state = "unknown"

    @staticmethod
    def _red_stop_button_visible(image) -> bool:
        """Detect Antigravity's red stop control in the lower-right composer.

        Scanning the whole lower half of the window made unrelated red status
        icons look like an active generation. The stop control sits in the
        composer at the far right, so inspect that small region at full pixel
        resolution and require a visible cluster of saturated red pixels.
        """
        width, height = image.size
        left = int(width * 0.82)
        top = int(height * 0.72)
        red_points = []
        pixels = image.load()
        for y in range(top, height):
            for x in range(left, width):
                red, green, blue = pixels[x, y][:3]
                if red >= 145 and red >= green * 1.45 and red >= blue * 1.35 and green < 135 and blue < 135:
                    red_points.append((x, y))
        if len(red_points) < 24:
            return False
        xs = [point[0] for point in red_points]
        ys = [point[1] for point in red_points]
        return max(xs) - min(xs) >= 4 and max(ys) - min(ys) >= 4
        
    def is_generating(self, hwnd=None) -> bool:
        """
        Takes a screenshot and checks for RED (PIL) OR checks for the 'Stop' button (UIA).
        Returns True if the AI is still working/thinking.
        """
        # --- 1. Fast PIXEL Check (Primary) ---
        capture_failed = False
        try:
            from PIL import ImageGrab
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            
            # DPI-AWARE CAPTURE: 
            # user32.GetWindowRect returns logical units. 
            # ImageGrab.grab (with bbox) expects physical pixels on Windows.
            try:
                import pyautogui
                physical_w, physical_h = ImageGrab.grab().size
                logical_w, logical_h = pyautogui.size()
                scale = physical_w / logical_w
            except Exception:
                scale = 1.0

            rect = wintypes.RECT()
            if hwnd and user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                # Convert logical rect to physical bbox
                bbox = (
                    int(rect.left * scale), 
                    int(rect.top * scale), 
                    int(rect.right * scale), 
                    int(rect.bottom * scale)
                )
                img = ImageGrab.grab(bbox=bbox)
            else:
                img = ImageGrab.grab() # Full screen fallback
                
            pixels = img.load()
            width, height = img.size
            
            blue_pixels_found = 0
            start_y = int(height * 0.7)
            
            for y in range(start_y, height, 5): 
                for x in range(0, width, 5):
                    r, g, b = pixels[x, y]
                    if b > 140 and r < b * 0.7 and g < b * 0.9:
                        blue_pixels_found += 1
            
            if self._red_stop_button_visible(img):
                self._last_state = "generating"
                return True
            
            if blue_pixels_found > 10:
                self._last_state = "ready_blue"
                return False
                
        except Exception as e:
            logger.debug(f"PIL check failed: {e}")
            self._last_state = "unknown"
            capture_failed = True

        if capture_failed:
            return False

        # Default fallbacks
        if self._last_state == "generating":
             # If we were generating but now checks failed, assume we possibly finished
             self._last_state = "ready_empty"
        elif self._last_state != "ready_blue":
             self._last_state = "ready_empty"
             
        return False
