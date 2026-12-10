import os
import sys
import tomllib
import aiohttp
from aiohttp import web
import asyncio
import threading
import logging
from log import LogFormatter
import socket
import pystray
from PIL import Image, ImageDraw
import webbrowser
import time
# from voicemeeterlib.error import InstallError

# Set up logging
stream_handler = logging.StreamHandler()
stream_handler.setLevel(logging.DEBUG)
stream_handler.setFormatter(LogFormatter())

log = logging.getLogger("main")
logging.basicConfig(level=logging.INFO, handlers=[stream_handler])
log.setLevel(logging.DEBUG)

try:
    import voicemeeterlib
except Exception as e:
    log.error(f"Voicemeeter installation error: {e}")
    log.error("Please ensure Voicemeeter is installed.")
    exit(1)

if getattr(sys, 'frozen', False):
    FILE_DIR = sys._MEIPASS
else:
    FILE_DIR = os.path.dirname(os.path.abspath(__file__))

print(f"Config file path: {os.path.join(FILE_DIR, 'config.toml')}")
with open(os.path.join(FILE_DIR, "config.toml"), "rb") as f:
    CONFIG = tomllib.load(f)

HOSTNAME = socket.gethostname()
IP_ADDRESS = socket.gethostbyname(HOSTNAME)
print(f"Host: {HOSTNAME}, IP: {IP_ADDRESS}")

OUTPUT_CHANNEL_NAMES = []
INPUT_EFFECT_NAMES = []
OUTPUT_EFFECT_NAMES = []
if CONFIG['voicemeeter']['kind'] == 'basic':
    OUTPUT_CHANNEL_NAMES = ['A1', 'A2']
elif CONFIG['voicemeeter']['kind'] == 'banana':
    OUTPUT_CHANNEL_NAMES = ['A1', 'A2', 'A3', 'B1', 'B2']
elif CONFIG['voicemeeter']['kind'] == 'potato':
    OUTPUT_CHANNEL_NAMES = ['A1', 'A2', 'A3', 'A4', 'A5', 'B1', 'B2', 'B3']
    INPUT_EFFECT_NAMES = ['reverb', 'delay', 'fx1', 'fx2']
    OUTPUT_EFFECT_NAMES = ['returnreverb', 'returndelay', 'returnfx1', 'returnfx2']


sessions = []

async def dirty_check():
    if server['vm'].pdirty:
        for session in sessions:
            session["dirty"] = True

def serialize_eq(eq):
    if not eq.channel or not eq.channel[0].cell:
        raise ValueError("no parametric EQ")
    return {
        "on": eq.on,
        "cells": [
            {
                "on": cell.on,
                "type": cell.type,
                "freq": cell.f,
                "gain": cell.gain,
                "q": cell.q,
            } for cell in eq.channel[0].cell
        ]
    }

def deserialize_eq(eq, data):
    eq.on = data.get("on", eq.on)
    for i, cell_data in enumerate(data.get("cells", [])):
        for channel_index, channel in enumerate(eq.channel):
            if i < len(channel.cell):
                cell = channel.cell[i]
                cell.on = cell_data.get("on", cell.on)
                cell.type = cell_data.get("type", cell.type)
                cell.f = cell_data.get("freq", cell.f)
                cell.gain = cell_data.get("gain", cell.gain)
                cell.q = cell_data.get("q", cell.q)

def serialize_vban(vm):
    return {
        "incoming": [
            {
                "enabled": stream.on,
                "name": stream.name,
                "ip": stream.ip,
                "port": stream.port,
                "samplerate": stream.sr,
                "channels": stream.channel,
                "format": stream.bit,
                "quality": stream.quality,
                "route": stream.route
            } for stream in vm.vban.instream[0:8]
        ],
        "outgoing": [
            {
                "enabled": stream.on,
                "name": stream.name,
                "ip": stream.ip,
                "port": stream.port,
                "samplerate": stream.sr,
                "channels": stream.channel,
                "format": stream.bit,
                "quality": stream.quality,
                "route": stream.route
            } for stream in vm.vban.outstream[0:8]
        ]
    }

async def send_vban(ws):
    try:
        message = serialize_vban(server['vm'])
        await ws.send_json({"vban": message})
    except Exception as e:
        log.error(f"Error sending VBAN data: {e}")

async def rec_vban(ws, data):
    try:
        stream = None
        if data["direction"] == "incoming":
            stream = server['vm'].vban.instream[data["index"]]
        elif data["direction"] == "outgoing":
            stream = server['vm'].vban.outstream[data["index"]]
        if stream:
            if stream.on != data["values"].get("enabled", stream.on):
                stream.on = data["values"].get("enabled", stream.on)
            if stream.name != data["values"].get("name", stream.name):
                stream.name = data["values"].get("name", stream.name)
            if stream.ip != data["values"].get("ip", stream.ip):
                stream.ip = data["values"].get("ip", stream.ip)
            if stream.port != data["values"].get("port", stream.port):
                stream.port = data["values"].get("port", stream.port)
            if stream.quality != data["values"].get("quality", stream.quality):
                stream.quality = data["values"].get("quality", stream.quality)
            if stream.route != data["values"].get("route", stream.route):
                stream.route = data["values"].get("route", stream.route)
            if data["direction"] == "outgoing":
                stream.sr = data["values"].get("samplerate", stream.sr)
                stream.channel = data["values"].get("channels", stream.channel)
                stream.bit = data["values"].get("format", stream.bit)
    except Exception as e:
        log.error(f"Error receiving VBAN data: {e}")

_MISSING = object()
_warned = set()

def _read(fn, what):
    """Reads a Voicemeeter parameter. Returns _MISSING if it does not exist on this
    Voicemeeter version (Basic/Banana have less parameters than Potato) instead of
    making the whole message fail."""
    try:
        return fn()
    except Exception as e:
        key = (what, type(e).__name__)
        if key not in _warned:
            _warned.add(key)
            log.warning(f"Cannot read {what}: {e} (parameter not available on this Voicemeeter version?)")
        return _MISSING

def _put(target, key, fn, what):
    value = _read(fn, what)
    if value is not _MISSING:
        target[key] = value

def _apply(what, fn):
    """Writes a Voicemeeter parameter, one failing parameter must not block the others."""
    try:
        fn()
    except Exception as e:
        log.error(f"Cannot set {what}: {e}")

async def send_busses(ws):
    try:
        message = {
            "busses": []
        }
        for bus in server['vm'].bus:
            i = bus.index
            device = getattr(bus, 'device', None)
            bus_data = {
                "isPhysical": device is not None,
                "fx": [getattr(bus, output, False) for output in OUTPUT_EFFECT_NAMES],
            }
            _put(bus_data, "label", lambda: bus.label, f"bus {i} label")
            _put(bus_data, "mono", lambda: bool(bus.mono), f"bus {i} mono")
            _put(bus_data, "mute", lambda: bus.mute, f"bus {i} mute")
            _put(bus_data, "sel", lambda: bus.sel, f"bus {i} sel")
            _put(bus_data, "gain", lambda: bus.gain, f"bus {i} gain")
            _put(bus_data, "monitor", lambda: bus.monitor, f"bus {i} monitor")
            _put(bus_data, "eq", lambda: serialize_eq(bus.eq), f"bus {i} eq")
            if device is not None:
                _put(bus_data, "device", lambda: device.name, f"bus {i} device")
                _put(bus_data, "device_rate", lambda: device.sr, f"bus {i} device rate")
                _put(bus_data, "delay", lambda: server['vm'].option.delay[i].get(), f"bus {i} delay")
            message["busses"].append(bus_data)
        await ws.send_json(message)
    except Exception as e:
        log.error(f"Error sending bus data: {e}")

async def send_strips(ws):
    try:
        message = {
            "strips": []
        }
        for strip in server['vm'].strip:
            i = strip.index
            is_physical = getattr(strip, 'eq', None) is not None
            device = getattr(strip, 'device', None)
            strip_data = {
                "isPhysical": is_physical,
                "routing": [getattr(strip, output, False) for output in OUTPUT_CHANNEL_NAMES],
                "fx": [getattr(strip, input, False) for input in INPUT_EFFECT_NAMES],
            }
            _put(strip_data, "label", lambda: strip.label, f"strip {i} label")
            _put(strip_data, "mute", lambda: strip.mute, f"strip {i} mute")
            _put(strip_data, "mono", lambda: strip.mono, f"strip {i} mono")
            _put(strip_data, "solo", lambda: strip.solo, f"strip {i} solo")
            _put(strip_data, "gain", lambda: strip.gain, f"strip {i} gain")
            _put(strip_data, "pan", lambda: strip.pan_x, f"strip {i} pan")
            _put(strip_data, "limit", lambda: strip.limit, f"strip {i} limit")
            if hasattr(strip, 'denoiser'):
                _put(strip_data, "denoiser", lambda: strip.denoiser.knob, f"strip {i} denoiser")
            if device is not None:
                _put(strip_data, "device", lambda: device.name, f"strip {i} device")
                _put(strip_data, "device_rate", lambda: device.sr, f"strip {i} device rate")
            if is_physical:
                _put(strip_data, "eq", lambda: serialize_eq(strip.eq), f"strip {i} eq")
            else:
                _put(strip_data, "band_eq", lambda: {
                    "bass": strip.bass,
                    "mid": strip.mid,
                    "treble": strip.treble,
                }, f"strip {i} band eq")
            if hasattr(strip, 'comp'):
                _put(strip_data, "compressor", lambda: {
                    "gainin": strip.comp.gainin,
                    "gainout": strip.comp.gainout,
                    "ratio": strip.comp.ratio,
                    "threshold": strip.comp.threshold,
                    "attack": strip.comp.attack,
                    "release": strip.comp.release,
                    "knee": strip.comp.knee,
                    "makeup": strip.comp.makeup,
                }, f"strip {i} compressor")
            if hasattr(strip, 'gate'):
                _put(strip_data, "gate", lambda: {
                    "threshold": strip.gate.threshold,
                    "damping": strip.gate.damping,
                    "bpsidechain": strip.gate.bpsidechain,
                    "attack": strip.gate.attack,
                    "hold": strip.gate.hold,
                    "release": strip.gate.release,
                }, f"strip {i} gate")
            message["strips"].append(strip_data)
        await ws.send_json(message)
    except Exception as e:
        log.error(f"Error sending strip data: {e}")

# The client only sends the values that changed: every key is optional and only
# the keys present in the message are written to Voicemeeter.

async def rec_busses(ws, data):
    try:
        bus = server['vm'].bus[data['index']]
        values = data.get('values', {})
    except Exception as e:
        log.error(f"Error updating bus: {e}")
        return
    i = data['index']
    for key in ('label', 'mute', 'gain', 'sel'):
        if key in values:
            _apply(f"bus {i} {key}", lambda key=key: setattr(bus, key, values[key]))
    if 'mono' in values:
        # bus.mono is a number in voicemeeterlib
        _apply(f"bus {i} mono", lambda: setattr(bus, 'mono', 1 if values['mono'] else 0))

    if 'eq' in values:
        _apply(f"bus {i} eq", lambda: deserialize_eq(bus.eq, values['eq']))

    if values.get('fx', None) is not None:
        for n, fx_value in enumerate(values['fx']):
            _apply(f"bus {i} fx {n}", lambda n=n, fx_value=fx_value: setattr(bus, OUTPUT_EFFECT_NAMES[n], fx_value))

    if 'delay' in values:
        _apply(f"bus {i} delay", lambda: server['vm'].option.delay[bus.index].set(values['delay']))

async def rec_strips(ws, data):
    try:
        strip = server['vm'].strip[data['index']]
        values = data.get('values', {})
    except Exception as e:
        log.error(f"Error updating strip: {e}")
        return
    i = data['index']
    for key in ('label', 'mute', 'mono', 'solo', 'gain', 'limit'):
        if key in values:
            _apply(f"strip {i} {key}", lambda key=key: setattr(strip, key, values[key]))
    if 'pan' in values:
        _apply(f"strip {i} pan", lambda: setattr(strip, 'pan_x', values['pan']))

    if hasattr(strip, 'eq'):
        if 'eq' in values:
            _apply(f"strip {i} eq", lambda: deserialize_eq(strip.eq, values['eq']))
    elif 'band_eq' in values:
        for key in ('bass', 'mid', 'treble'):
            if key in values['band_eq']:
                _apply(f"strip {i} {key}", lambda key=key: setattr(strip, key, values['band_eq'][key]))

    if 'denoiser' in values and hasattr(strip, 'denoiser'):
        _apply(f"strip {i} denoiser", lambda: setattr(strip.denoiser, 'knob', values['denoiser']))

    if values.get('routing', None) is not None:
        for n, enabled in enumerate(values['routing']):
            if n < len(OUTPUT_CHANNEL_NAMES):
                _apply(f"strip {i} routing {n}", lambda n=n, enabled=enabled: setattr(strip, OUTPUT_CHANNEL_NAMES[n], enabled))

    if values.get('fx', None) is not None:
        for n, fx_value in enumerate(values['fx']):
            _apply(f"strip {i} fx {n}", lambda n=n, fx_value=fx_value: setattr(strip, INPUT_EFFECT_NAMES[n], fx_value))

    if values.get('compressor', None) is not None and hasattr(strip, 'comp'):
        for key in ('gainin', 'gainout', 'ratio', 'threshold', 'attack', 'release', 'knee', 'makeup'):
            if key in values['compressor']:
                _apply(f"strip {i} compressor {key}", lambda key=key: setattr(strip.comp, key, values['compressor'][key]))

    if values.get('gate', None) and hasattr(strip, 'gate'):
        for key in ('threshold', 'damping', 'bpsidechain', 'attack', 'hold', 'release'):
            if key in values['gate']:
                _apply(f"strip {i} gate {key}", lambda key=key: setattr(strip.gate, key, values['gate'][key]))

async def set_device(ws, data):
    try:
        channel = None
        if data['channel_type'] == 'input':
            channel = server['vm'].strip[data['channel_index']]
        else:
            channel = server['vm'].bus[data['channel_index']]
        if data['device_type'] == 'wdm':
            channel.device.wdm = data['device_name']
        elif data['device_type'] == 'ks':
            channel.device.ks = data['device_name']
        elif data['device_type'] == 'mme':
            channel.device.mme = data['device_name']
    except Exception as e:
        log.error(f"Error setting device: {e}")

async def parameter_poller(ws, session):
    while not ws.closed:
        await dirty_check()
        if session['dirty']:
            if session['ignoreUpdate']:
                session['ignoreUpdate'] = False
            else:
                await send_busses(ws)
                await send_strips(ws)
                await send_vban(ws)
            session['dirty'] = False
        await asyncio.sleep(CONFIG['general']['polling_interval'])

async def level_poller(ws):
    while not ws.closed:
        # Send level updates to client
        try:
            levels = {
                "levels": {
                    "inputs": [strip.levels.postfader for strip in server['vm'].strip],
                    "outputs": [bus.levels.all for bus in server['vm'].bus],
                    "timestamp": time.time()
                }
            }
            await ws.send_json(levels)
        except Exception as e:
            log.error(f"Error sending levels: {e}")
        await asyncio.sleep(CONFIG['levels']['polling_interval'])

async def init_message(ws):
    # Send initial message to client
    await ws.send_json({
        "setup": {
            "version": server['vm'].version,
            "type": server['vm'].type,
            "inputs": len(server['vm'].strip),
            "outputs": len(server['vm'].bus),
            "devices": {
                "input": [server['vm'].device.input(i) for i in range(server['vm'].device.ins)],
                "output": [server['vm'].device.output(i) for i in range(server['vm'].device.outs)]
            },
            "hostname": HOSTNAME,
            "ip_address": IP_ADDRESS
        }
    })

async def websocket_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    log.info("Websocket connected")
    await init_message(ws)
    session = {"ignoreUpdate": False, "dirty": False}
    sessions.append(session)

    parameter_polling_task = asyncio.create_task(parameter_poller(ws, session))
    if CONFIG['levels']['enabled']:
        level_polling_task = asyncio.create_task(level_poller(ws))

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = msg.json()
                if data.get("type") == "update":
                    await send_busses(ws)
                    await send_strips(ws)
                    await send_vban(ws)
                elif data.get("type") == "bus":
                    await rec_busses(ws, data)
                    session["ignoreUpdate"] = True
                elif data.get("type") == "strip":
                    await rec_strips(ws, data)
                    session["ignoreUpdate"] = True
                elif data.get("type") == "vban":
                    await rec_vban(ws, data)
                    session["ignoreUpdate"] = True
                elif data.get("type") == "action":
                    if data.get("action") == "restart-audio-engine":
                        server['vm'].command.restart()
                    if data.get("action") == "set-monitor-channel":
                        index = data.get("index", 0)
                        server['vm'].bus[index].monitor = True
                elif data.get("type") == "device":
                    await set_device(ws, data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                log.error(f"WS Error: {ws.exception}")
    finally:
        log.info("Websocket disconnected")
        sessions.remove(session)

        parameter_polling_task.cancel()
        level_polling_task and level_polling_task.cancel()
        await parameter_polling_task
        await level_polling_task

    return ws

async def index(request):
    return web.FileResponse(os.path.join(FILE_DIR, 'web/index.html'))

# ----------------------------
# Main App
# ----------------------------

def start_server_thread():
    def target():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def server_main():
            try:
                with voicemeeterlib.api(CONFIG['voicemeeter']['kind']) as v:
                    server['vm'] = v
                    if CONFIG['voicemeeter']['lock']:
                        v.command.lock = True

                    runner = web.AppRunner(app)
                    await runner.setup()
                    site = web.TCPSite(runner, server['host'], server['port'])
                    await site.start()
                    log.info(f"Server started at http://{server['host']}:{server['port']}")

                    # wait until shutdown is requested
                    await server['shutdown_event'].wait()

                    log.info("Shutting down server...")
                    await runner.cleanup()
                    if CONFIG['voicemeeter']['lock']:
                        v.command.lock = False
            except Exception as e:
                log.error(f"Server error: {e}")

        shutdown_event = asyncio.Event()
        server['shutdown_event'] = shutdown_event
        server['loop'] = loop

        try:
            loop.run_until_complete(server_main())
        finally:
            loop.close()

    t = threading.Thread(target=target, daemon=True)
    server['thread'] = t
    t.start()

def stop_server():
    loop = server.get('loop')
    if loop and server.get('shutdown_event'):
        loop.call_soon_threadsafe(lambda: server['shutdown_event'].set())

# Tray Menu Actions
def menu_open_ui(icon, item):
        url = f"http://{server['host']}:{server['port']}/"
        webbrowser.open(url)

def menu_restart_audio_engine(icon, item):
    loop = server.get('loop')
    if loop and server.get('vm'):
        loop.call_soon_threadsafe(lambda: server['vm'].command.restart())

def menu_quit_app(icon, item):
    log.info("Quit requested from tray")
    icon.stop()
    stop_server()

if __name__ == '__main__':
    app = web.Application()
    app.router.add_get('/', index)
    app.router.add_get('/ws', websocket_handler)
    app.router.add_static('/', path=os.path.join(FILE_DIR, 'web'), name='web')

    # Server state shared between threads
    server = {
        'thread': None,
        'loop': None,
        'shutdown_event': None,
        'vm': None,
        'host': CONFIG['http']['host'],
        'port': CONFIG['http']['port']
    }

    # Start server in background thread
    start_server_thread()

    # Setup tray icon
    def make_icon_image(size=64):
        ico_path = os.path.join(FILE_DIR, "icon.ico")
        img = Image.open(ico_path)
        img = img.convert("RGBA")
        if img.size != (size, size):
            img = img.resize((size, size), Image.LANCZOS)
        return img

    icon_image = make_icon_image()

    # Build and run tray icon (runs in main thread)
    tray_menu = pystray.Menu(
        pystray.MenuItem('Open UI', menu_open_ui),
        pystray.MenuItem('Restart audio engine', menu_restart_audio_engine),
        pystray.MenuItem('Quit', menu_quit_app)
    )

    tray_icon = pystray.Icon('vmremote', icon_image, 'MeeterLink Server', tray_menu)

    try:
        tray_icon.run()
    finally:
        stop_server()