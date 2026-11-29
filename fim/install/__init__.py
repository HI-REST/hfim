# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Installing on a Local Machine.

Everything hfim installs lives under $HFIM_HOME (default ~/.hfim): the SDK
releases in sdk/<version>, the simulator registry in simulators/, native
builds in sim/ (HFIM_NATIVE_ROOT), and the temporary clones an install
builds from in tmp/. Versions come from the packages' release tags (v<x.y.z>),
inside the ranges a template pins. Nothing is cloned into the working
directory; `--path <checkout>` registers a linked checkout for people who
develop a package.

The Server's installs are fim/provision's; they reuse the simulator install
here with the Server's Machine Environment.
"""
