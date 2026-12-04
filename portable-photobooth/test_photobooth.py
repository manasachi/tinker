from pathlib import Path
import io
import importlib.util
import json
import os
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sys
import subprocess
import threading
import wave

from PIL import Image, ImageChops

from photobooth import (
    PhotoBooth, PiCamera, Session, USBCamera, create_camera,
    find_usb_camera_device, lcd_geometry, place_on_lcd, show_error,
    shutter_wav, play_shutter_sound, render_strip_footer, submit_layout, main,
)


@unittest.skipUnless(importlib.util.find_spec("gpiozero"), "Requires python3-gpiozero")
class SelectButtonTests(unittest.TestCase):
    def setUp(self):
        from gpiozero import Device
        from gpiozero.pins.mock import MockFactory

        self.factory = MockFactory()
        factory_patch = patch.object(Device, "pin_factory", self.factory)
        factory_patch.start()
        self.addCleanup(factory_patch.stop)
        self.app = object.__new__(PhotoBooth)
        self.app.root = Mock()
        self.app.root.grab_current.return_value = None
        self.app.select_input = None
        self.app.select_poll = None
        self.app.closed = False
        self.target = Mock()
        self.target.cget.return_value = "normal"
        self.app.select_target = self.target
        clock = patch("photobooth.time.monotonic", return_value=0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.app.enable_select_button()
        self.addCleanup(self.app.select_input.close)

    def sample(self, pressed, at):
        pin = self.factory.pin(16)
        pin.drive_low() if pressed else pin.drive_high()
        self.clock.return_value = at
        self.app.poll_select_button()

    def test_bounce_and_holding_produce_one_press_until_stable_release(self):
        for state, at in (
            (True, .01), (False, .03), (True, .05), (True, .16),
            (True, 1), (False, 1.01), (True, 1.03), (True, 1.2),
        ):
            self.sample(state, at)
        self.target.invoke.assert_called_once()
        self.sample(False, 1.3)
        self.sample(False, 1.41)
        self.sample(True, 1.5)
        self.sample(True, 1.61)
        self.assertEqual(self.target.invoke.call_count, 2)

    def test_press_does_not_transfer_to_another_screen(self):
        self.sample(True, .01)
        replacement = Mock()
        self.app.select_target = replacement
        self.sample(True, .12)
        self.target.invoke.assert_not_called()
        replacement.invoke.assert_not_called()

    def test_physical_print_does_not_submit_unless_explicitly_enabled(self):
        self.app.print_button = self.target
        self.app.status = Mock()
        self.app.select_print_enabled = False
        self.sample(True, .01)
        self.sample(True, .12)
        self.target.invoke.assert_not_called()
        self.app.status.config.assert_called_once_with(text="Button detected; no print sent")
        self.sample(False, .2)
        self.sample(False, .31)
        self.app.select_print_enabled = True
        self.sample(True, .4)
        self.sample(True, .51)
        self.target.invoke.assert_called_once()

    def test_modal_disabled_and_inactive_screens_ignore_press(self):
        for mode in ("modal", "disabled", "inactive"):
            with self.subTest(mode=mode):
                self.app.root.grab_current.return_value = Mock() if mode == "modal" else None
                self.target.cget.return_value = "disabled" if mode == "disabled" else "normal"
                self.app.select_target = None if mode == "inactive" else self.target
                self.sample(True, 1)
                self.sample(True, 1.2)
                self.sample(False, 2)
                self.sample(False, 2.2)
                self.target.invoke.assert_not_called()

    def test_closed_input_reports_failure_and_stops_polling(self):
        self.app.select_input.close()
        with patch("photobooth.show_error") as error, self.assertLogs(level="ERROR"):
            self.app.poll_select_button()
        error.assert_called_once()
        self.assertIsNone(self.app.select_input)
        self.assertIsNone(self.app.select_poll)

    def test_backend_specific_gpio_busy_error_is_reported_as_setup_failure(self):
        class BackendError(Exception):
            pass

        self.app.select_input.close()
        self.app.select_input = None
        with patch("gpiozero.Button", side_effect=BackendError("GPIO busy")):
            with self.assertRaisesRegex(RuntimeError, "GPIO16.*GPIO busy"):
                self.app.enable_select_button()
        self.assertIsNone(self.app.select_input)

    def test_button_held_when_enabled_requires_release_before_action(self):
        self.app.select_input.close()
        held = Mock(is_pressed=True)
        with patch("gpiozero.Button", return_value=held):
            self.app.enable_select_button()
        self.clock.return_value = 1
        self.app.poll_select_button()
        self.target.invoke.assert_not_called()
        held.is_pressed = False
        self.app.poll_select_button()
        self.clock.return_value = 1.2
        self.app.poll_select_button()
        held.is_pressed = True
        self.clock.return_value = 2
        self.app.poll_select_button()
        self.clock.return_value = 2.2
        self.app.poll_select_button()
        self.target.invoke.assert_called_once()


class StripFooterTests(unittest.TestCase):
    def test_text_wraps_and_fits_inside_the_footer_margins(self):
        for text in (
            "Happy Birthday, Sam!",
            "Thanks for celebrating with us! " * 3,
            "Happy Birthday\nNovember 2026",
        ):
            with self.subTest(text=text):
                footer = render_strip_footer(text)
                self.assertEqual(footer.size, (591, 291))
                bounds = ImageChops.difference(
                    footer, Image.new("RGB", footer.size, "black"),
                ).getbbox()
                self.assertIsNotNone(bounds)
                left, top, right, bottom = bounds
                self.assertGreaterEqual(left, 18)
                self.assertGreaterEqual(top, 18)
                self.assertLessEqual(right, 573)
                self.assertLessEqual(bottom, 273)
                self.assertEqual(footer.getpixel((0, 0)), (0, 0, 0))
                self.assertEqual(footer.getextrema(), ((0, 255), (0, 255), (0, 255)))

    def test_text_that_cannot_fit_is_rejected_without_truncation(self):
        for text in ("W" * 100, "Party\n" * 30):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "too long"):
                    render_strip_footer(text)

    def test_older_pillow_reports_an_actionable_error(self):
        with patch("PIL.ImageFont.load_default", side_effect=TypeError("size")):
            with self.assertRaisesRegex(RuntimeError, "Pillow 10.1"):
                render_strip_footer("Party")

    def test_host_can_supply_initial_text_before_launch(self):
        with patch.object(sys, "argv", ["photobooth.py", "--strip-text", "Party night"]), \
                patch("photobooth.tk.Tk"), patch("photobooth.PhotoBooth") as booth:
            main()
        self.assertEqual(booth.call_args.args[-1], "Party night")

    def test_invalid_host_text_is_rejected_before_opening_gui(self):
        with patch.object(sys, "argv", ["photobooth.py", "--strip-text", "W" * 100]), \
                patch("photobooth.tk.Tk") as root, patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 2)
        root.assert_not_called()


class ShutterSoundTests(unittest.TestCase):
    def test_click_is_a_short_nonempty_pcm_wave(self):
        with wave.open(io.BytesIO(shutter_wav()), "rb") as audio:
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getframerate(), 22050)
            self.assertAlmostEqual(audio.getnframes() / audio.getframerate(), .06)
            self.assertTrue(any(audio.readframes(audio.getnframes())))

    def test_playback_uses_default_audio_device_with_timeout(self):
        with patch("photobooth.subprocess.run") as run:
            play_shutter_sound()
        run.assert_called_once_with(
            ["aplay", "-q"], input=shutter_wav(), check=True,
            capture_output=True, timeout=2,
        )

    def test_audio_device_error_is_not_hidden(self):
        error = subprocess.CalledProcessError(1, ["aplay"], stderr=b"No audio device")
        with patch("photobooth.subprocess.run", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "No audio device"):
                play_shutter_sound()


class LCDLaunchTests(unittest.TestCase):
    def output(self, transform="normal"):
        return {
            "name": "SPI-1", "enabled": True, "transform": transform, "scale": 1.0,
            "position": {"x": 1920, "y": 0},
            "modes": [{"width": 480, "height": 320, "current": True}],
        }

    def test_lcd_geometry_follows_output_rotation_and_position(self):
        for transform, dimensions in (
            ("normal", (480, 320)), ("90", (320, 480)), ("270", (320, 480)),
        ):
            with self.subTest(transform=transform), patch(
                "photobooth.subprocess.run",
                return_value=SimpleNamespace(stdout=json.dumps([self.output(transform)])),
            ):
                self.assertEqual(lcd_geometry(), (*dimensions, 1920, 0))

    def test_missing_disabled_or_unconfigured_lcd_reports_error(self):
        disabled = self.output()
        disabled["enabled"] = False
        no_mode = self.output()
        no_mode["modes"] = []
        for outputs in ([], [disabled], [no_mode]):
            with self.subTest(outputs=outputs), patch(
                "photobooth.subprocess.run",
                return_value=SimpleNamespace(stdout=json.dumps(outputs)),
            ):
                with self.assertRaises(ValueError):
                    lcd_geometry()

    def test_lcd_window_has_no_decoration_and_uses_exact_output_bounds(self):
        root = Mock()
        place_on_lcd(root, (320, 480, -320, 0))
        root.overrideredirect.assert_called_once_with(True)
        root.geometry.assert_called_once_with("320x480-320+0")

    def test_lcd_error_dialog_stays_inside_lcd_bounds(self):
        root = Mock()
        root.overrideredirect.return_value = True
        root.winfo_geometry.return_value = "320x480+1920+0"
        root.winfo_width.return_value = 320
        with patch("photobooth.tk.Toplevel") as top, \
                patch("photobooth.tk.Label"), patch("photobooth.tk.Message"), \
                patch("photobooth.tk.Button") as button, \
                patch("photobooth.messagebox.showerror") as desktop_error:
            show_error(root, "Camera failed", "No camera detected")
        dialog = top.return_value
        top.assert_called_once_with(root)
        dialog.geometry.assert_called_once_with("320x480+1920+0")
        dialog.grab_set.assert_called_once()
        root.wait_window.assert_called_once_with(dialog)
        self.assertEqual(button.call_args.kwargs["command"], dialog.destroy)
        desktop_error.assert_not_called()

    def test_normal_window_keeps_standard_error_dialog(self):
        root = Mock()
        root.overrideredirect.return_value = False
        with patch("photobooth.messagebox.showerror") as desktop_error:
            show_error(root, "Camera failed", "No camera detected")
        desktop_error.assert_called_once_with("Camera failed", "No camera detected", parent=root)


class FakeCamera:
    def capture_file(self, path: str) -> None:
        Path(path).write_bytes(b"test photo")


class SessionTests(unittest.TestCase):
    def test_allowed_options_save_exact_number_in_order(self):
        for count in (3, 4):
            for interval in (5, 10):
                with self.subTest(count=count, interval=interval):
                    with tempfile.TemporaryDirectory() as directory:
                        session = Session(count, interval, Path(directory) / "session")
                        for _ in range(count):
                            session.capture_next(FakeCamera())
                        self.assertEqual(
                            [path.name for path in session.photos],
                            [f"photo_{i:02d}.jpg" for i in range(1, count + 1)],
                        )
                        self.assertTrue(all(path.is_file() for path in session.photos))
                        with self.assertRaises(ValueError):
                            session.capture_next(FakeCamera())

    def test_invalid_options(self):
        for count, interval in ((2, 5), (5, 10), (3, 0), (4, 7)):
            with self.subTest(count=count, interval=interval):
                with self.assertRaises(ValueError):
                    Session(count, interval, Path("unused"))

    def test_strip_count_defaults_to_one_sheet_and_rejects_unsupported_quantities(self):
        self.assertEqual(Session(3, 5, Path("unused")).strip_count, 2)
        self.assertEqual(Session(3, 5, Path("unused")).sheet_count, 1)
        for strips in (0, 9, -1, 1.5, True):
            with self.subTest(strips=strips):
                with self.assertRaisesRegex(ValueError, "1 and 8 photo strips"):
                    Session(3, 5, Path("unused"), strip_count=strips)
        for strips in range(1, 9):
            self.assertEqual(
                Session(3, 5, Path("unused"), strip_count=strips).sheet_count,
                (strips + 1) // 2,
            )

    def test_failed_capture_is_not_added_to_review(self):
        class BrokenCamera:
            def capture_file(self, path: str) -> None:
                raise OSError("Camera disconnected")

        with tempfile.TemporaryDirectory() as directory:
            session = Session(3, 5, Path(directory))
            with self.assertRaisesRegex(OSError, "Camera disconnected"):
                session.capture_next(BrokenCamera())
            self.assertEqual(session.photos, [])
            session.capture_next(FakeCamera())
            self.assertEqual(session.photos[0].name, "photo_01.jpg")

    def test_print_layout_dimensions_order_duplicate_strips_and_originals(self):
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]

        class ColorCamera:
            def __init__(self):
                self.index = 0

            def capture_file(self, path: str) -> None:
                Image.new("RGB", (800, 450), colors[self.index]).save(path)
                self.index += 1

        for count, strips in ((3, 2), (3, 4), (4, 2), (4, 4)):
            with self.subTest(count=count, strips=strips), tempfile.TemporaryDirectory() as directory:
                session = Session(count, 5, Path(directory), strip_count=strips)
                self.assertEqual(session.sheet_count, strips // 2)
                camera = ColorCamera()
                for _ in range(count):
                    session.capture_next(camera)
                originals = [path.read_bytes() for path in session.photos]
                layout = session.prepare_print_layout()
                self.assertEqual(layout.name, "print_layout.png")
                self.assertEqual(len(session.photos), count)
                with Image.open(layout) as sheet:
                    self.assertEqual(sheet.size, (1182, 1748))
                    self.assertAlmostEqual(
                        sheet.width / sheet.height, 100 / 148, delta=1 / sheet.height,
                    )
                    self.assertAlmostEqual(sheet.width / 300 * 25.4, 100, delta=0.1)
                    self.assertAlmostEqual(sheet.height / 300 * 25.4, 148, delta=0.1)
                    self.assertEqual(sheet.mode, "RGB")
                    self.assertAlmostEqual(sheet.info["dpi"][0], 300, places=1)
                    self.assertAlmostEqual(sheet.info["dpi"][1], 300, places=1)
                    left = sheet.crop((0, 0, 591, 1748))
                    right = sheet.crop((591, 0, 1182, 1748))
                    self.assertIsNone(ImageChops.difference(left, right).getbbox())
                    self.assertEqual(sheet.getpixel((0, 0)), (0, 0, 0))
                    for x in (0, 590, 591, 1181):
                        self.assertEqual(sheet.getpixel((x, 900)), (0, 0, 0))
                    for strip in (left, right):
                        for box in (
                            (0, 0, 591, 18), (0, 1730, 591, 1748),
                            (0, 0, 18, 1748), (573, 0, 591, 1748),
                        ):
                            self.assertIsNone(strip.crop(box).getbbox())
                    slot_height = (1748 - 36 - 12 * (count - 1)) // count
                    for index, color in enumerate(colors[:count]):
                        y = 18 + index * (slot_height + 12) + slot_height // 2
                        actual = sheet.getpixel((300, y))
                        self.assertTrue(all(abs(a - b) <= 2 for a, b in zip(actual, color)))
                    for index in range(count - 1):
                        y = 18 + index * (slot_height + 12) + slot_height + 6
                        self.assertEqual(sheet.getpixel((300, y)), (0, 0, 0))
                self.assertEqual([path.read_bytes() for path in session.photos], originals)

    def test_print_layout_rejects_incomplete_session(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Session(3, 5, Path(directory))
            session.capture_next(FakeCamera())
            with self.assertRaisesRegex(ValueError, "Capture all photos"):
                session.prepare_print_layout()
            self.assertFalse((session.directory / "print_layout.png").exists())

    def test_message_reserves_rounded_one_sixth_and_blank_text_uses_full_height(self):
        colors = ("red", "green", "blue", "yellow")
        for count in (3, 4):
            for text in ("", " \t\n ", "Happy Birthday, Sam!"):
                with self.subTest(count=count, text=text), tempfile.TemporaryDirectory() as output:
                    session = Session(count, 5, Path(output), strip_text=text)
                    for index in range(count):
                        path = Path(output) / f"photo_{index}.jpg"
                        Image.new("RGB", (800, 450), colors[index]).save(path)
                        session.photos.append(path)
                    originals = [path.read_bytes() for path in session.photos]
                    with Image.open(session.prepare_print_layout()) as sheet:
                        self.assertEqual(sheet.size, (1182, 1748))
                        self.assertAlmostEqual(sheet.info["dpi"][0], 300, places=1)
                        self.assertIsNone(ImageChops.difference(
                            sheet.crop((0, 0, 591, 1748)),
                            sheet.crop((591, 0, 1182, 1748)),
                        ).getbbox())
                        photo_area_height = 1457 if text.strip() else 1748
                        self.assertLessEqual(abs(291 - 1748 / 6), 0.5)
                        slot_height = (photo_area_height - 36 - 12 * (count - 1)) // count
                        for index, path in enumerate(session.photos):
                            with Image.open(path) as original:
                                color = original.getpixel((0, 0))
                            y = 18 + index * (slot_height + 12) + slot_height // 2
                            self.assertEqual(sheet.getpixel((300, y)), color)
                        if text.strip():
                            self.assertIsNone(ImageChops.difference(
                                sheet.crop((0, 1457, 591, 1748)),
                                render_strip_footer(text.strip()),
                            ).getbbox())
                            self.assertEqual(sheet.getpixel((300, 1456)), (0, 0, 0))
                        else:
                            self.assertEqual(sheet.getpixel((300, 1650)), color)
                            self.assertEqual(session.strip_text, "")
                    self.assertEqual([path.read_bytes() for path in session.photos], originals)

    def test_print_layout_reports_unreadable_photo(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Session(3, 5, Path(directory))
            for _ in range(3):
                session.capture_next(FakeCamera())
            with self.assertRaises(OSError):
                session.prepare_print_layout()
            self.assertEqual(len(session.photos), 3)
            self.assertFalse((session.directory / "print_layout.png").exists())

    def test_print_layout_honors_exif_orientation(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Session(3, 5, Path(directory))
            photo = Image.new("RGB", (200, 100), "red")
            photo.paste("blue", (100, 0, 200, 100))
            exif = Image.Exif()
            exif[274] = 6  # Rotate 90 degrees clockwise for display.
            for index in range(3):
                path = Path(directory) / f"photo_{index + 1:02d}.jpg"
                photo.save(path, exif=exif)
                session.photos.append(path)
            with Image.open(session.prepare_print_layout()) as sheet:
                top = sheet.getpixel((300, 100))
                bottom = sheet.getpixel((300, 500))
                self.assertGreater(top[0], 240)
                self.assertGreater(bottom[2], 240)


class LayoutFlowTests(unittest.TestCase):
    def make_app(self):
        app = PhotoBooth.__new__(PhotoBooth)
        app.compact = False
        app.portrait = False
        app.closed = False
        app.active = True
        app.previewing = True
        app.preview_ready = True
        app.shutter_sound = False
        app.sound_worker = None
        app.print_started = False
        app.print_worker = Mock()
        for name in ("root", "worker", "camera", "session", "status", "countdown",
                     "clear", "label", "button", "sound_warning"):
            setattr(app, name, Mock())
        app.root.overrideredirect.return_value = False
        app.session.photos = []
        app.session.photo_count = 3
        app.session.interval = 5
        app.session.strip_count = 2
        app.session.sheet_count = 1
        app.strip_count = Mock()
        app.strip_count.get.return_value = 4
        app.strip_text = Mock()
        app.strip_text.get.return_value = "Party night"
        return app

    def test_start_uses_fixed_positioning_countdown_for_either_interval(self):
        for interval in (5, 10):
            with self.subTest(interval=interval):
                app = self.make_app()
                app.active = False
                app.output = Path("unused")
                app.count = Mock()
                app.count.get.return_value = 3
                app.interval = Mock()
                app.interval.get.return_value = interval
                app.tick = Mock()
                app.request_preview = Mock()
                app.frame = Mock()
                with patch("photobooth.tk.Frame"), patch("photobooth.tk.Label"):
                    app.start()
                app.tick.assert_called_once_with(15, app.session)
                app.request_preview.assert_called_once_with(app.session)
                self.assertEqual(app.session.interval, interval)
                self.assertEqual(app.session.strip_count, 4)
                self.assertEqual(app.session.sheet_count, 2)
                self.assertEqual(app.session.strip_text, "Party night")

    def test_first_capture_waits_fifteen_seconds_then_uses_selected_interval(self):
        for count in (3, 4):
            for interval in (5, 10):
                with self.subTest(count=count, interval=interval):
                    app = self.make_app()
                    app.camera = Mock()
                    app.session.photo_count = count
                    app.session.interval = interval
                    app.session.photos = []
                    events = []
                    capture_times = []
                    now = 0

                    def schedule(delay, callback, *args):
                        events.append((now + delay / 1000, callback, args))

                    def capture(camera):
                        capture_times.append(now)
                        app.session.photos.append(Path(f"photo_{len(capture_times)}.jpg"))
                        return app.session.photos[-1]

                    def submit(callback, *args):
                        future = Future()
                        future.set_result(callback(*args))
                        return future

                    app.session.capture_next.side_effect = capture
                    app.worker.submit.side_effect = submit
                    app.root.after.side_effect = schedule
                    app.tick(15, app.session)
                    app.worker.submit.assert_not_called()
                    while events:
                        events.sort(key=lambda event: event[0])
                        now, callback, args = events.pop(0)
                        callback(*args)
                    self.assertEqual(len(capture_times), count)
                    self.assertEqual(capture_times[0], 16)
                    for previous, current in zip(capture_times, capture_times[1:]):
                        self.assertAlmostEqual(current - previous, interval + 1.05)

    def test_final_capture_prepares_layout_without_stopping_live_preview(self):
        app = self.make_app()
        app.session.photos = [Path(f"photo_{i}.jpg") for i in range(3)]
        app.session.photo_count = 3
        future = Future()
        future.set_result(app.session.photos[-1])
        app.check_capture(future, app.session)
        app.worker.submit.assert_called_once_with(app.session.prepare_print_layout)
        app.button.assert_not_called()
        app.root.after.assert_called_once_with(
            50, app.check_layout, app.worker.submit.return_value, app.session
        )
        self.assertTrue(app.previewing)

    def test_layout_failure_is_visible_and_originals_remain_saved(self):
        app = self.make_app()
        future = Future()
        future.set_exception(OSError("Disk full"))
        with patch("photobooth.messagebox.showerror") as showerror:
            app.check_layout(future, app.session)
        showerror.assert_called_once()
        self.assertIn("Disk full", showerror.call_args.args[1])
        self.assertEqual(app.button.call_args.args[0], "Don't print")
        self.assertTrue(app.previewing)

    def test_successful_layout_offers_only_print_choices_with_live_preview(self):
        app = self.make_app()
        future = Future()
        future.set_result(Path("print_layout.png"))
        with patch("photobooth.messagebox.showerror") as showerror:
            app.check_layout(future, app.session)
        showerror.assert_not_called()
        self.assertEqual(
            [call.args[0] for call in app.button.call_args_list],
            ["Print 2 strips", "Don't print"],
        )
        self.assertNotIn("state", app.button.call_args_list[0].kwargs)
        self.assertTrue(app.active)
        self.assertTrue(app.previewing)
        app.clear.assert_not_called()
        app.countdown.pack_forget.assert_called_once()

    def test_repeated_print_taps_submit_only_once_with_selected_strip_count(self):
        app = self.make_app()
        app.session.directory = Path("saved-session")
        app.session.sheet_count = 2
        app.session.strip_count = 3
        app.print_button = Mock()
        app.done_button = Mock()
        app.start_print(app.session)
        app.start_print(app.session)
        app.print_worker.submit.assert_called_once_with(
            submit_layout,
            Path("saved-session/print_layout.png"), 3,
        )
        app.print_button.config.assert_called_once_with(state="disabled")
        app.done_button.config.assert_called_once_with(state="disabled")

    def test_print_submission_is_not_reported_as_completion(self):
        app = self.make_app()
        future = Future()
        future.set_result(42)
        app.check_print(future, app.session, None)
        app.status.config.assert_called_once_with(text="Print job 42 submitted")
        app.root.after.assert_called_once_with(2000, app.poll_print, app.session, 42)

    def test_eight_strips_allow_time_for_all_four_sheets(self):
        app = self.make_app()
        app.session.sheet_count = 4
        future = Future()
        future.set_result(42)
        with patch("photobooth.time.monotonic", return_value=100):
            app.check_print(future, app.session, None)
        self.assertEqual(app.print_deadline, 580)

    def test_print_completion_enables_done_without_reenabling_print(self):
        app = self.make_app()
        app.done_button = Mock()
        app.print_button = Mock()
        future = Future()
        future.set_result(("completed", "Complete"))
        app.check_print(future, app.session, 42)
        app.done_button.config.assert_called_once_with(text="Done", state="normal")
        app.print_button.config.assert_not_called()

    def test_print_failure_is_visible_and_never_resubmitted(self):
        app = self.make_app()
        app.done_button = Mock()
        future = Future()
        future.set_exception(RuntimeError("Connection lost"))
        with patch("photobooth.show_error") as error, self.assertLogs("photobooth"):
            app.check_print(future, app.session, None)
        self.assertIn("Connection lost", error.call_args.args[2])
        app.print_worker.submit.assert_not_called()
        app.done_button.config.assert_called_once_with(text="Done", state="normal")

    def test_finished_session_cannot_capture_extra_photos(self):
        app = self.make_app()
        app.session.photos = [Path(f"photo_{i}.jpg") for i in range(3)]
        app.tick(0, app.session)
        app.worker.submit.assert_not_called()
        app.root.after.assert_not_called()

    def test_sound_is_queued_only_after_successful_capture(self):
        app = self.make_app()
        app.shutter_sound = True
        app.sound_worker = Mock()
        app.tick = Mock()
        future = Future()
        app.check_capture(future, app.session)
        app.sound_worker.submit.assert_not_called()
        future.set_result(Path("photo.jpg"))
        app.check_capture(future, app.session)
        app.sound_worker.submit.assert_called_once_with(play_shutter_sound)
        app.tick.assert_called_once_with(5, app.session)

    def test_failed_capture_does_not_make_a_shutter_sound(self):
        app = self.make_app()
        app.shutter_sound = True
        app.sound_worker = Mock()
        app.show_options = Mock()
        future = Future()
        future.set_exception(OSError("Camera disconnected"))
        with patch("photobooth.messagebox.showerror"):
            app.check_capture(future, app.session)
        app.sound_worker.submit.assert_not_called()

    def test_sound_failure_is_visible_without_aborting_the_photo_session(self):
        app = self.make_app()
        app.shutter_sound = True
        future = Future()
        future.set_exception(FileNotFoundError("aplay not installed"))
        with self.assertLogs("photobooth", level="WARNING") as logs:
            app.check_sound(future, app.session)
        self.assertIn("aplay not installed", logs.output[0])
        self.assertFalse(app.shutter_sound)
        self.assertTrue(app.active)
        app.sound_warning.config.assert_called_once_with(text="Sound unavailable")

    def test_old_sound_failure_does_not_change_a_new_session(self):
        app = self.make_app()
        old_session = app.session
        app.session = Mock()
        app.shutter_sound = True
        future = Future()
        future.set_exception(OSError("Audio device disconnected"))
        with self.assertLogs("photobooth", level="WARNING"):
            app.check_sound(future, old_session)
        self.assertTrue(app.shutter_sound)
        app.sound_warning.config.assert_not_called()

    def test_preview_renders_and_schedules_only_one_next_frame(self):
        app = self.make_app()
        app.preview_frame = Mock()
        app.preview_frame.winfo_width.return_value = 800
        app.preview_frame.winfo_height.return_value = 360
        app.preview_label = Mock()
        future = Future()
        future.set_result(Image.new("RGB", (640, 360), "green"))
        with patch("PIL.ImageTk.PhotoImage") as image:
            app.check_preview(future, app.session)
        app.preview_label.config.assert_called_once_with(image=image.return_value, text="")
        self.assertTrue(app.preview_ready)
        app.root.after.assert_called_once_with(80, app.request_preview, app.session)

    def test_unfinished_preview_polls_without_submitting_more_frames(self):
        app = self.make_app()
        future = Future()
        app.check_preview(future, app.session)
        app.worker.submit.assert_not_called()
        app.root.after.assert_called_once_with(50, app.check_preview, future, app.session)

    def test_preview_failure_stops_countdown_and_reports_error(self):
        app = self.make_app()
        app.show_options = Mock()
        future = Future()
        future.set_exception(OSError("Camera disconnected"))
        with patch("photobooth.messagebox.showerror") as showerror:
            app.check_preview(future, app.session)
        self.assertIn("Camera disconnected", showerror.call_args.args[1])
        self.assertFalse(app.active)
        self.assertFalse(app.previewing)
        app.show_options.assert_called_once()
        app.tick(0, app.session)
        app.worker.submit.assert_not_called()

    def test_capture_waits_if_camera_is_not_ready_at_end_of_countdown(self):
        app = self.make_app()
        app.preview_ready = False
        app.tick(0, app.session)
        app.worker.submit.assert_not_called()
        app.root.after.assert_called_once_with(50, app.tick, 0, app.session)
        app.preview_ready = True
        app.tick(0, app.session)
        app.countdown.config.assert_called_with(text="Smile!")
        app.worker.submit.assert_not_called()
        app.root.after.assert_called_with(1000, app.capture_photo, app.session)
        app.capture_photo(app.session)
        app.worker.submit.assert_called_once()

    def test_old_session_and_shutdown_callbacks_do_not_change_ui(self):
        for stale_session, closed, previewing in (
            (True, False, True), (False, True, True), (False, False, False)
        ):
            with self.subTest(stale=stale_session, closed=closed, previewing=previewing):
                app = self.make_app()
                session = app.session
                if stale_session:
                    app.session = Mock()
                app.closed = closed
                app.previewing = previewing
                app.request_preview(session)
                app.check_preview(Future(), session)
                app.root.after.assert_not_called()
                app.worker.submit.assert_not_called()

    def test_start_ignores_duplicate_click_while_active(self):
        app = self.make_app()
        app.start()
        app.clear.assert_not_called()


class PiCameraTests(unittest.TestCase):
    def test_missing_camera_reports_actionable_error_without_opening_device(self):
        camera_class = Mock()
        camera_class.global_camera_info.return_value = []
        with patch.dict(
            sys.modules,
            picamera2=SimpleNamespace(Picamera2=camera_class),
            libcamera=SimpleNamespace(controls=Mock()),
        ):
            camera = PiCamera()
            with self.assertRaisesRegex(RuntimeError, "No camera detected"):
                camera.prepare()
        camera_class.assert_not_called()
        self.assertIsNone(camera.camera)

    def test_preview_and_capture_share_one_camera_and_enable_autofocus(self):
        hardware = Mock()
        hardware.camera_controls = {"AfMode": ()}
        hardware.capture_image.return_value = Image.new("RGB", (2304, 1296), "red")
        picamera2 = SimpleNamespace(Picamera2=Mock(return_value=hardware))
        libcamera = SimpleNamespace(
            controls=SimpleNamespace(AfModeEnum=SimpleNamespace(Continuous=2))
        )
        with patch.dict(sys.modules, picamera2=picamera2, libcamera=libcamera), \
                patch("time.sleep"):
            camera = PiCamera()
            preview = camera.preview_image()
            camera.capture_file("photo.jpg")
            self.assertEqual(preview.size, (640, 360))
            self.assertEqual(preview.getpixel((0, 0)), (255, 0, 0))
            picamera2.Picamera2.assert_called_once()
            hardware.create_still_configuration.assert_called_once_with(
                main={"size": (2304, 1296), "format": "RGB888"}, buffer_count=2
            )
            hardware.set_controls.assert_called_once_with({"AfMode": 2})
            hardware.capture_image.assert_called_once_with("main")
            hardware.capture_file.assert_called_once_with("photo.jpg")
            camera.close()
            hardware.close.assert_called_once()

    def test_failed_camera_setup_closes_device_and_allows_retry(self):
        hardware = Mock()
        hardware.camera_controls = {}
        hardware.start.side_effect = [OSError("Camera busy"), None]
        picamera2 = SimpleNamespace(Picamera2=Mock(return_value=hardware))
        libcamera = SimpleNamespace(controls=Mock())
        with patch.dict(sys.modules, picamera2=picamera2, libcamera=libcamera), \
                patch("time.sleep"):
            camera = PiCamera()
            with self.assertRaisesRegex(OSError, "Camera busy"):
                camera.prepare()
            self.assertIsNone(camera.camera)
            hardware.close.assert_called_once()
            camera.prepare()
            self.assertIs(camera.camera, hardware)
            hardware.set_controls.assert_not_called()
            camera.close()


class USBCameraTests(unittest.TestCase):
    @staticmethod
    def jpeg_bytes(color: str, size: tuple[int, int] = (1920, 1080)) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, format="JPEG")
        return buf.getvalue()

    def test_find_usb_camera_device_selects_uvc_capture_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uvc_drv = root / "drivers" / "uvcvideo"
            isp_drv = root / "drivers" / "bcm2835-isp"
            uvc_drv.mkdir(parents=True)
            isp_drv.mkdir(parents=True)

            # Non-USB video node
            (root / "video13" / "device").mkdir(parents=True)
            (root / "video13" / "index").write_text("0\n")
            (root / "video13" / "device" / "driver").symlink_to(isp_drv)

            # UVC metadata node (index 1) should be skipped
            (root / "video1" / "device").mkdir(parents=True)
            (root / "video1" / "index").write_text("1\n")
            (root / "video1" / "device" / "driver").symlink_to(uvc_drv)

            # UVC video capture node (index 0)
            (root / "video2" / "device").mkdir(parents=True)
            (root / "video2" / "index").write_text("0\n")
            (root / "video2" / "device" / "driver").symlink_to(uvc_drv)

            self.assertEqual(find_usb_camera_device(root), "/dev/video2")

    def test_create_camera_auto_prefers_usb_when_present(self):
        with patch("photobooth.find_usb_camera_device", return_value="/dev/video0"):
            cam = create_camera("auto", (480, 270))
            self.assertIsInstance(cam, USBCamera)
            self.assertEqual(cam.preview_size, (480, 270))
        with patch("photobooth.find_usb_camera_device", return_value=None):
            cam = create_camera("auto", (640, 360))
            self.assertIsInstance(cam, PiCamera)
        self.assertIsInstance(create_camera("csi"), PiCamera)
        self.assertIsInstance(create_camera("usb", usb_device="/dev/video4"), USBCamera)

    def test_missing_usb_camera_raises_actionable_error(self):
        with patch("photobooth.find_usb_camera_device", return_value=None):
            camera = USBCamera()
            with self.assertRaisesRegex(RuntimeError, "No USB camera detected"):
                camera.prepare()

    def test_usb_camera_preview_and_capture_stream_fresh_frames(self):
        frame1 = self.jpeg_bytes("red", (1920, 1080))
        frame2 = self.jpeg_bytes("blue", (1920, 1080))
        send_second = threading.Event()
        stop_stream = threading.Event()

        class FakeStdout:
            def __init__(self):
                self.step = 0

            def read(self, _n):
                if self.step == 0:
                    self.step = 1
                    return frame1
                if self.step == 1:
                    send_second.wait(timeout=2.0)
                    self.step = 2
                    return frame2
                stop_stream.wait(timeout=2.0)
                return b""

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        fake_proc.stdout = FakeStdout()
        fake_proc.stderr = io.BytesIO(b"")
        fake_proc.terminate.side_effect = stop_stream.set

        with patch("photobooth.subprocess.Popen", return_value=fake_proc) as popen, \
                tempfile.TemporaryDirectory() as tmp:
            camera = USBCamera(preview_size=(640, 360), device="/dev/video0", frame_timeout=2.0)
            preview = camera.preview_image()
            self.assertEqual(preview.size, (640, 360))
            out = Path(tmp) / "shot.jpg"
            send_second.set()
            camera.capture_file(str(out))
            self.assertTrue(out.exists())
            with Image.open(out) as captured:
                self.assertEqual(captured.size, (1920, 1080))
            popen.assert_called_once()
            camera.close()
            fake_proc.terminate.assert_called_once()


@unittest.skipUnless(
    os.environ.get("PHOTOBOOTH_GUI_TESTS") == "1",
    "Set PHOTOBOOTH_GUI_TESTS=1 in a desktop session to test real Tk widgets.",
)
class DisplayLayoutTests(unittest.TestCase):
    def test_physical_select_follows_start_and_print_but_not_text_or_busy_screens(self):
        with tempfile.TemporaryDirectory() as output:
            root = tk.Tk()
            root.withdraw()
            app = PhotoBooth(root, Path(output), False, portrait=True)
            try:
                self.assertIn("Start", app.select_target.cget("text"))
                app.show_text_settings()
                self.assertIsNone(app.select_target)
                app.show_options()
                with patch.object(app, "request_preview"), patch.object(app, "tick"):
                    app.select_target.invoke()
                self.assertTrue(app.active)
                self.assertIsNone(app.select_target)
                future = Future()
                future.set_result(Path("print_layout.png"))
                app.check_layout(future, app.session)
                self.assertIs(app.select_target, app.print_button)
                with patch.object(app.print_worker, "submit") as submit:
                    app.select_target.invoke()
                    app.start_print(app.session)
                submit.assert_called_once()
                self.assertIsNone(app.select_target)
                self.assertTrue(app.print_started)
            finally:
                for callback in root.tk.call("after", "info"):
                    root.after_cancel(callback)
                app.close()

    def test_guest_print_button_submits_selected_copies_and_reaches_done(self):
        for strips in (1, 3, 8):
            with self.subTest(strips=strips), tempfile.TemporaryDirectory() as output:
                root = tk.Tk()
                app = PhotoBooth(root, Path(output), False, portrait=True)
                try:
                    app.strip_count.set(strips)
                    with patch.object(app, "request_preview"), patch.object(app, "tick"):
                        app.start()
                    future = Future()
                    future.set_result(Path("print_layout.png"))
                    app.check_layout(future, app.session)
                    schedule = root.after
                    with patch("photobooth.submit_layout", return_value=42) as submit, \
                            patch("photobooth.job_status", return_value=("completed", "Complete")), \
                            patch.object(root, "after", side_effect=lambda delay, callback, *args:
                                         schedule(min(delay, 10), callback, *args)):
                        app.print_button.invoke()
                        app.start_print(app.session)
                        deadline = time.monotonic() + 5
                        while app.done_button.cget("text") != "Done" and time.monotonic() < deadline:
                            root.update()
                            time.sleep(.01)
                    submit.assert_called_once_with(
                        app.session.directory / "print_layout.png", strips,
                    )
                    self.assertEqual(app.done_button.cget("text"), "Done")
                    self.assertEqual(str(app.print_button.cget("state")), "disabled")
                    self.assert_layout_fits(root, 320, 480)
                    app.done_button.invoke()
                    self.assertFalse(app.active)
                finally:
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    app.close()

    def press(self, app, text):
        widgets = [app.frame]
        for widget in widgets:
            widgets.extend(widget.winfo_children())
            if isinstance(widget, (tk.Button, ttk.Button)) and widget.cget("text") == text:
                widget.invoke()
                return
        self.fail(f"Button not found: {text}")

    def assert_layout_fits(self, root, width, height):
        root.update_idletasks()
        self.assertLessEqual(root.winfo_reqwidth(), width)
        self.assertLessEqual(root.winfo_reqheight(), height)

    def test_completed_session_keeps_refreshing_live_view_until_dont_print(self):
        class StreamingCamera:
            def __init__(self):
                self.frames = 0

            def preview_image(self):
                self.frames += 1
                return Image.new("RGB", (320, 180), "blue" if self.frames % 2 else "green")

            def capture_file(self, path):
                Image.new("RGB", (320, 180), "red").save(path)

            def close(self):
                pass

        for count, interval in ((3, 5), (4, 10)):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as output:
                root = tk.Tk()
                root.withdraw()
                app = PhotoBooth(root, Path(output), False, portrait=True)
                app.camera = StreamingCamera()
                app.count.set(count)
                app.interval.set(interval)
                app.strip_count.set(4)
                app.strip_text.set("Party night")
                schedule = root.after
                result = {"finished": False, "first_frame": None}

                def finish():
                    for callback in root.tk.call("after", "info"):
                        root.after_cancel(callback)
                    app.close()

                def observe():
                    choices = [
                        widget for widget in app.frame.winfo_children()
                        if isinstance(widget, tk.Button) and widget.cget("text") == "Don't print"
                    ]
                    if choices:
                        image = app.preview_label.cget("image")
                        if result["first_frame"] is None:
                            result["first_frame"] = image
                        elif image and image != result["first_frame"]:
                            choices[0].invoke()
                            result["finished"] = not app.active and not app.previewing
                            finish()
                            return
                    schedule(20, observe)

                try:
                    with patch.object(
                        root, "after",
                        side_effect=lambda delay, callback, *args: schedule(
                            10 if delay == 1000 else delay, callback, *args,
                        ),
                    ):
                        schedule(0, app.start)
                        schedule(20, observe)
                        schedule(8000, finish)
                        root.mainloop()
                    self.assertTrue(result["finished"], "Live view did not refresh after completion")
                    self.assertEqual(len(app.session.photos), count)
                    self.assertEqual(app.session.strip_count, 4)
                    self.assertEqual(app.session.sheet_count, 2)
                    self.assertEqual(app.session.strip_text, "Party night")
                    self.assertEqual(app.strip_text.get(), "Party night")
                    self.assertTrue(all(path.is_file() for path in app.session.photos))
                    self.assertTrue((app.session.directory / "print_layout.png").is_file())
                finally:
                    if not app.closed:
                        finish()

    def test_touch_text_editor_saves_clears_cancels_and_preserves_choices(self):
        for compact, portrait, width, height in (
            (True, False, 480, 320), (False, False, 800, 480),
            (True, True, 320, 480),
        ):
            with self.subTest(portrait=portrait, compact=compact):
                root = tk.Tk()
                root.withdraw()
                with patch.object(root, "winfo_screenwidth", return_value=width), \
                        patch.object(root, "winfo_screenheight", return_value=height):
                    app = PhotoBooth(
                        root, Path("unused"), False, compact=compact, portrait=portrait,
                    )
                try:
                    self.assertEqual(app.compact, compact)
                    self.assertEqual(app.portrait, portrait)
                    app.count.set(3)
                    app.interval.set(10)
                    app.strip_count.set(4)
                    self.press(app, "Strip text: off")
                    self.assert_layout_fits(root, width, height)
                    for title in ("H", "Aa", "i", "Space", "123", "2", "0", "2", "6", "!", "Back"):
                        self.press(app, title)
                    self.assertEqual(app.text_entry.get("1.0", "end-1c"), "Hi 2026")
                    self.press(app, "!")
                    self.press(app, "Save")
                    self.assertEqual(app.strip_text.get(), "Hi 2026!")
                    self.assertEqual((app.count.get(), app.interval.get(), app.strip_count.get()), (3, 10, 4))
                    self.assert_layout_fits(root, width, height)
                    self.press(app, "Strip text: on")
                    self.assertEqual(app.text_entry.get("1.0", "end-1c"), "Hi 2026!")
                    self.press(app, "Clear")
                    self.press(app, "Cancel")
                    self.assertEqual(app.strip_text.get(), "Hi 2026!")
                    self.press(app, "Strip text: on")
                    self.press(app, "Clear")
                    self.press(app, "Save")
                    self.assertEqual(app.strip_text.get(), "")
                    self.press(app, "Strip text: off")
                    app.text_entry.insert("1.0", "W" * 100)
                    self.press(app, "Save")
                    self.assertIn("too long", app.text_error.cget("text"))
                    self.assertEqual(app.strip_text.get(), "")
                    self.assert_layout_fits(root, width, height)
                    self.press(app, "Cancel")
                    self.assertEqual((app.count.get(), app.interval.get(), app.strip_count.get()), (3, 10, 4))
                finally:
                    app.close()

    def test_options_live_preview_and_print_choices_fit_all_display_sizes(self):
        for compact, portrait, width, height in (
            (True, False, 480, 320), (False, False, 800, 480),
            (True, True, 320, 480),
        ):
            with self.subTest(compact=compact, portrait=portrait), tempfile.TemporaryDirectory() as output:
                root = tk.Tk()
                root.withdraw()
                with patch.object(root, "winfo_screenwidth", return_value=width), \
                        patch.object(root, "winfo_screenheight", return_value=height):
                    app = PhotoBooth(root, Path(output), False, compact=compact, portrait=portrait)
                try:
                    self.assertEqual(app.compact, compact)
                    self.assertEqual(app.portrait, portrait)
                    self.assert_layout_fits(root, width, height)
                    self.assertEqual(app.strip_count.get(), 2)
                    self.assertIn("2 strips  /  1 sheet", app.summary.get())
                    app.count.set(3)
                    app.interval.set(10)
                    widgets = [app.frame]
                    minus_btns, plus_btns, strip_labels = [], [], []
                    for widget in widgets:
                        widgets.extend(widget.winfo_children())
                        if isinstance(widget, tk.Button) and widget.cget("text") == "−":
                            minus_btns.append(widget)
                        elif isinstance(widget, tk.Button) and widget.cget("text") == "+":
                            plus_btns.append(widget)
                        elif isinstance(widget, tk.Label) and (
                            str(widget.cget("textvariable")) == str(app.strip_count)
                        ):
                            strip_labels.append(widget)
                    self.assertEqual(len(minus_btns), 1)
                    self.assertEqual(len(plus_btns), 1)
                    self.assertEqual(len(strip_labels), 1)
                    minus_btn, plus_btn = minus_btns[0], plus_btns[0]
                    minus_btn.invoke()
                    self.assertEqual(app.strip_count.get(), 1)
                    minus_btn.invoke()
                    self.assertEqual(app.strip_count.get(), 1)
                    for strips in range(1, 9):
                        if strips > 1:
                            plus_btn.invoke()
                        self.assertEqual(app.strip_count.get(), strips)
                        sheets = (strips + 1) // 2
                        self.assertEqual(
                            app.summary.get(),
                            f"3 photos  /  10 seconds between shots\n"
                            f"{strips} {'strip' if strips == 1 else 'strips'}  /  "
                            f"{sheets} {'sheet' if sheets == 1 else 'sheets'}",
                        )
                        self.assertGreaterEqual(plus_btn.winfo_reqheight(), 40)
                        self.assert_layout_fits(root, width, height)
                    plus_btn.invoke()
                    self.assertEqual(app.strip_count.get(), 8)
                    for _ in range(4):
                        minus_btn.invoke()
                    self.assertEqual(app.strip_count.get(), 4)
                    with patch.object(app, "request_preview"), patch.object(app, "tick"):
                        app.start()
                    app.status.config(text="Get situated! Photo 1 of 4")
                    app.countdown.config(text="Smile!")
                    self.assert_layout_fits(root, width, height)
                    session = app.session
                    self.assertEqual(session.strip_count, 4)
                    self.assertEqual(session.sheet_count, 2)
                    session.directory.mkdir()
                    for index in range(3):
                        path = session.directory / f"photo_{index}.jpg"
                        Image.new("RGB", (800, 450), "green").save(path)
                        session.photos.append(path)
                    future = Future()
                    future.set_result(Path("print_layout.png"))
                    app.check_layout(future, session)
                    self.assert_layout_fits(root, width, height)
                    self.assertTrue(app.active)
                    self.assertTrue(app.previewing)
                    self.assertTrue(app.preview_label.winfo_exists())
                    choices = [
                        widget for widget in app.frame.winfo_children()
                        if isinstance(widget, tk.Button)
                    ]
                    self.assertEqual(
                        [button.cget("text") for button in choices],
                        [
                            "Print 4 strips",
                            "Don't print",
                        ],
                    )
                    self.assertEqual(str(choices[0].cget("state")), "normal")
                    frame = Future()
                    frame.set_result(Image.new("RGB", (640, 360), "blue"))
                    app.check_preview(frame, session)
                    self.assertIsNotNone(app.image)
                    choices[1].invoke()
                    self.assertFalse(app.active)
                    self.assertFalse(app.previewing)
                    self.assertTrue(all(path.is_file() for path in session.photos))
                    self.assertEqual(session.strip_count, 4)
                    self.assertEqual(app.strip_count.get(), 2)
                    self.assert_layout_fits(root, width, height)
                finally:
                    app.close()

    def test_small_display_selects_compact_layout_automatically(self):
        root = tk.Tk()
        root.withdraw()
        with patch.object(root, "winfo_screenwidth", return_value=480), \
                patch.object(root, "winfo_screenheight", return_value=320):
            app = PhotoBooth(root, Path("unused"), False)
        try:
            self.assertTrue(app.compact)
            self.assertEqual(app.camera.preview_size, (480, 270))
            self.assert_layout_fits(root, 480, 320)
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
