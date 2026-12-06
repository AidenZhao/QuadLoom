"""Blender-side code: the JSON/TCP bridge server and the retopology ops.

These modules run INSIDE Blender's Python (they import bpy/bmesh) and are
never imported by the agent process. Blender is started with
``--python quadloom/blender/bridge_server.py`` (see BlenderClient.launch).
They ship inside the package so a regular ``pip install`` finds them.
"""
