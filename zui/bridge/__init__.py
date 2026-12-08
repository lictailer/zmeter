"""zui.bridge: lets the old core use declarative devices (ADR 004, decision 7).

This is the "zui bridge adapter" transition interface of ADR 003, removed at
the end of phase 5. It has three parts:

* ``facade``: ``make_logic_facade`` builds a real logic class per device class
  with ``get_``/``set_`` methods, ``ARRAY_GETTERS`` and ``SNAPSHOT_GETTERS``,
  so ``MainWindow`` discovery, the router and setup capture see a declarative
  device like an old-style one;
* ``widget``: ``BridgeWidget``, the AutoPanel with ``.logic`` and the
  old-style lifecycle methods;
* ``registration``: ``declarative_registration`` returns a complete
  ``DriverRegistration`` that imports the device lazily.

Only this package of ``zui`` may import ``core``. Import the parts from their
modules; this package imports nothing at load. ``zui.bridge.registration``
imports the panel modules only when a device is built, so ``core`` can import it inside
a registration function while the registry is assembled.
"""
