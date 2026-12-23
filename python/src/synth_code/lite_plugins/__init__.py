"""Forge Lite, Rhodes Lite and Index Lite: three local plugins shipped inside this package.

``source/`` holds their code as data. It is never imported from here. ``pins`` names every
file with its digest, ``installer`` copies checked files into the owner's folder, and
``discovery`` says which plugins are installed and which are on in a workspace.
"""

from __future__ import annotations
