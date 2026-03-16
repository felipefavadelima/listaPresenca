import asyncio
import csv
import queue
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import ttkbootstrap as tb
from ttkbootstrap.constants import BOTH, YES
from tkinter import filedialog, messagebox
from tkinter.scrolledtext import ScrolledText
from PIL import Image, ImageTk
import qrcode
from bleak import BleakScanner

APP_TITLE = 'USP Presença'
SERVICE_UUID = '7f6d9001-1b61-4d3c-9b32-6d4c4c2e9001'
MANUFACTURER_ID = 0x1234
CSV_HEADERS = ['session_id', 'data', 'hora', 'numero_usp', 'device_suffix', 'ble_address']


def now_strs():
    n = datetime.now()
    return n.strftime('%Y-%m-%d'), n.strftime('%H:%M:%S')


@dataclass
class PresenceEvent:
    numero_usp: str
    device_suffix: str
    session_hex: str
    ble_address: str


class BLEWorker:
    def __init__(self, session_hex_getter, event_queue, log_fn):
        self._get_session_hex = session_hex_getter
        self._queue = event_queue
        self._log = log_fn
        self._thread = None
        self._stop = threading.Event()
        self._loop = None
        self._scanner = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()
        self._log('BLE ligado')

    def stop(self):
        self._stop.set()
        if self._loop:
            self._loop.call_soon_threadsafe(lambda: None)
        self._log('BLE desligando')

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._scan_loop())

    async def _scan_loop(self):
        def detection_callback(device, advertisement_data):
            try:
                if self._stop.is_set():
                    return
                service_uuids = [u.lower() for u in (advertisement_data.service_uuids or [])]
                if SERVICE_UUID.lower() not in service_uuids:
                    return
                md = (advertisement_data.manufacturer_data or {}).get(MANUFACTURER_ID)
                if not md:
                    return
                parsed = self._parse_payload(bytes(md))
                if not parsed:
                    self._log('BLE inválido')
                    return
                session_hex, numero_usp, device_suffix = parsed
                current = self._get_session_hex()
                if not current or session_hex != current:
                    return
                self._queue.put(
                    PresenceEvent(
                        numero_usp=numero_usp,
                        device_suffix=device_suffix,
                        session_hex=session_hex,
                        ble_address=(device.address or '').strip(),
                    )
                )
            except Exception as e:
                self._log(f'BLE erro: {e}')

        self._scanner = BleakScanner(detection_callback=detection_callback, service_uuids=[SERVICE_UUID])
        try:
            await self._scanner.start()
            cycle = 0
            while not self._stop.is_set():
                cycle += 1
                await asyncio.sleep(2.0)
            await self._scanner.stop()
        except Exception as e:
            self._log(f'BLE falhou: {e}')

    @staticmethod
    def _parse_payload(payload: bytes):
        # bytes: [session(4)][len(1)][usp ascii N][device(3)]
        if len(payload) < 9:
            return None
        session_hex = payload[:4].hex().upper()
        usp_len = payload[4]
        if usp_len < 5 or usp_len > 10:
            return None
        expected = 4 + 1 + usp_len + 3
        if len(payload) != expected:
            return None
        usp_bytes = payload[5:5 + usp_len]
        if any(b < 48 or b > 57 for b in usp_bytes):
            return None
        numero_usp = usp_bytes.decode('ascii')
        device_suffix = payload[-3:].hex().upper()
        return session_hex, numero_usp, device_suffix


class QRWindow(tb.Toplevel):
    def __init__(self, master, session_hex: str):
        super().__init__(master)
        self.title(APP_TITLE)
        self.geometry('480x480')
        self.minsize(240, 240)
        self.configure(padx=0, pady=0)
        self.session_hex = session_hex
        self._img_label = tb.Label(self)
        self._img_label.pack(fill=BOTH, expand=YES)
        self._base_image = self._make_qr(session_hex)
        self.bind('<Configure>', self._on_resize)
        self._render()

    def _make_qr(self, token: str):
        qr = qrcode.QRCode(border=2, box_size=12)
        qr.add_data(f'USP:{token}')
        qr.make(fit=True)
        return qr.make_image(fill_color='black', back_color='white').convert('RGB')

    def _on_resize(self, _event=None):
        self._render()

    def _render(self):
        w = max(self.winfo_width(), 240)
        h = max(self.winfo_height(), 240)
        side = max(100, min(w, h) - 12)
        img = self._base_image.resize((side, side), Image.LANCZOS)
        self._photo = ImageTk.PhotoImage(img)
        self._img_label.configure(image=self._photo)


class App(tb.Window):
    def __init__(self):
        super().__init__(themename='flatly')
        self.title(APP_TITLE)
        self.geometry('860x620')
        self.minsize(820, 560)

        self.csv_path = tb.StringVar(value='')
        self.session_hex = None
        self.qr_window = None
        self.events = queue.Queue()
        self.recorded = set()
        self.bound_devices = {}  # numero_usp -> device suffix
        self.ble = BLEWorker(self._get_session_hex, self.events, self.log)

        self._build_ui()
        self.after(250, self._drain_events)

    def _build_ui(self):
        top = tb.Frame(self, padding=16)
        top.pack(fill='x')
        tb.Label(top, text=APP_TITLE, font=('Segoe UI', 20, 'bold')).pack(anchor='w')

        row = tb.Frame(self, padding=(16, 0, 16, 8))
        row.pack(fill='x')
        tb.Entry(row, textvariable=self.csv_path).pack(side='left', fill='x', expand=True, padx=(0, 8))
        tb.Button(row, text='CSV', command=self.choose_csv, bootstyle='secondary').pack(side='left', padx=4)
        self.start_btn = tb.Button(row, text='Iniciar', command=self.start_session, bootstyle='success')
        self.start_btn.pack(side='left', padx=4)
        self.stop_btn = tb.Button(row, text='Encerrar', command=self.stop_session, bootstyle='danger', state='disabled')
        self.stop_btn.pack(side='left', padx=4)
        self.qr_btn = tb.Button(row, text='QR', command=self.show_qr, bootstyle='primary', state='disabled')
        self.qr_btn.pack(side='left', padx=4)

        mid = tb.Frame(self, padding=(16, 8, 16, 8))
        mid.pack(fill='both', expand=True)

        left = tb.Labelframe(mid, text='Presenças', padding=10)
        left.pack(side='left', fill='both', expand=True, padx=(0, 8))
        self.listbox = tb.Treeview(left, columns=('usp', 'hora'), show='headings', height=18)
        self.listbox.heading('usp', text='Número USP')
        self.listbox.heading('hora', text='Hora')
        self.listbox.column('usp', width=220, anchor='center')
        self.listbox.column('hora', width=120, anchor='center')
        self.listbox.pack(fill='both', expand=True)

        right = tb.Labelframe(mid, text='Log', padding=10)
        right.pack(side='left', fill='both', expand=True)
        self.logbox = ScrolledText(right, height=18, font=('Consolas', 10))
        self.logbox.pack(fill='both', expand=True)
        self.logbox.configure(state='disabled')

        self.status_var = tb.StringVar(value='Pronto')
        tb.Label(self, textvariable=self.status_var, anchor='w', padding=(16, 8)).pack(fill='x')

    def choose_csv(self):
        initialfile = f"{datetime.now().strftime('%Y%m%d')}_presencas.csv"
        path = filedialog.asksaveasfilename(
            title='Salvar CSV',
            defaultextension='.csv',
            filetypes=[('CSV', '*.csv')],
            initialfile=initialfile,
        )
        if path:
            self.csv_path.set(path)

    def _ensure_csv(self):
        path = self.csv_path.get().strip()
        if not path:
            raise ValueError('Escolha um CSV')
        p = Path(path)
        if not p.exists():
            with p.open('w', newline='', encoding='utf-8') as f:
                csv.writer(f).writerow(CSV_HEADERS)

    def start_session(self):
        try:
            self._ensure_csv()
        except Exception as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        self.session_hex = secrets.token_hex(4).upper()
        self.recorded.clear()
        for i in self.listbox.get_children():
            self.listbox.delete(i)
        self.status_var.set('Chamada aberta')
        self.start_btn.configure(state='disabled')
        self.stop_btn.configure(state='normal')
        self.qr_btn.configure(state='normal')
        self.log(f'Sessão {self.session_hex}')
        self.ble.start()

    def stop_session(self):
        self.ble.stop()
        self.session_hex = None
        self.status_var.set('Pronto')
        self.start_btn.configure(state='normal')
        self.stop_btn.configure(state='disabled')
        self.qr_btn.configure(state='disabled')
        if self.qr_window and self.qr_window.winfo_exists():
            self.qr_window.destroy()
        self.log('Sessão encerrada')

    def show_qr(self):
        if not self.session_hex:
            return
        if self.qr_window and self.qr_window.winfo_exists():
            self.qr_window.lift()
            return
        self.qr_window = QRWindow(self, self.session_hex)

    def _get_session_hex(self):
        return self.session_hex

    def _drain_events(self):
        try:
            while True:
                ev = self.events.get_nowait()
                self._handle_presence(ev)
        except queue.Empty:
            pass
        self.after(250, self._drain_events)

    def _handle_presence(self, ev: PresenceEvent):
        if not self.session_hex:
            return
        if ev.numero_usp in self.recorded:
            return
        bound = self.bound_devices.get(ev.numero_usp)
        if bound is None:
            self.bound_devices[ev.numero_usp] = ev.device_suffix
        elif bound != ev.device_suffix:
            self.log(f'Conflito {ev.numero_usp}')
            return
        date_s, time_s = now_strs()
        with open(self.csv_path.get(), 'a', newline='', encoding='utf-8') as f:
            csv.writer(f).writerow([self.session_hex, date_s, time_s, ev.numero_usp, ev.device_suffix, ev.ble_address])
        self.recorded.add(ev.numero_usp)
        self.listbox.insert('', 'end', values=(ev.numero_usp, time_s))
        self.log(f'OK {ev.numero_usp} {ev.device_suffix} {ev.ble_address}')

    def log(self, msg: str):
        stamp = datetime.now().strftime('%H:%M:%S')
        self.logbox.configure(state='normal')
        self.logbox.insert('end', f'[{stamp}] {msg}\n')
        self.logbox.see('end')
        self.logbox.configure(state='disabled')


if __name__ == '__main__':
    app = App()
    app.mainloop()
