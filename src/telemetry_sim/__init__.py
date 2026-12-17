"""MQTT Telemetry Lab - a standards-based, asyncio-powered IoT telemetry simulator.

The simulator generates realistic mock payloads for many industries (vehicles, flights,
banks, schools, construction, healthcare, energy, cold chain), drives every field with
configurable behaviours (``inc`` / ``dec`` / ``stale`` / ``walk`` / ...), and records the
alerts a correct application *should* raise - so you can verify alerting logic before
physical devices exist.
"""

__version__ = "1.0.0"

__all__ = ["__version__"]
