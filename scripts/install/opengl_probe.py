"""Verify GLES2 shaders and framebuffer readback in an isolated process."""

import argparse
import ctypes as C
import json


def bind(library, name, arguments, result=C.c_uint):
    function = getattr(library, name)
    function.argtypes, function.restype = arguments, result
    return function


def probe(platform):
    android = platform == "android"
    egl = C.CDLL("libEGL.so" if android else "libEGL.so.1")
    gl = C.CDLL("libGLESv2.so" if android else "libGLESv2.so.2")
    pointer, integer = C.c_void_p, C.c_int
    bind(egl, "eglInitialize", [pointer, C.POINTER(integer), C.POINTER(integer)])
    bind(egl, "eglBindAPI", [C.c_uint])
    bind(egl, "eglCreateContext", [pointer] * 3 + [C.POINTER(integer)], pointer)
    bind(egl, "eglMakeCurrent", [pointer] * 4)
    bind(egl, "eglDestroyContext", [pointer] * 2)
    bind(egl, "eglDestroySurface", [pointer] * 2)
    bind(egl, "eglTerminate", [pointer])
    if android:
        bind(egl, "eglGetDisplay", [pointer], pointer)
        display = egl.eglGetDisplay(None)
    else:
        bind(egl, "eglGetPlatformDisplay", [C.c_uint, pointer, pointer], pointer)
        display = egl.eglGetPlatformDisplay(0x31DD, None, None)
    major, minor = integer(), integer()
    if not egl.eglInitialize(display, C.byref(major), C.byref(minor)):
        raise RuntimeError("EGL initialization failed")
    context = surface = None
    try:
        if not egl.eglBindAPI(0x30A0):
            raise RuntimeError("EGL GLES selection failed")
        config = pointer()
        if android:
            bind(
                egl,
                "eglChooseConfig",
                [
                    pointer,
                    C.POINTER(integer),
                    C.POINTER(pointer),
                    integer,
                    C.POINTER(integer),
                ],
            )
            bind(
                egl,
                "eglCreatePbufferSurface",
                [pointer, pointer, C.POINTER(integer)],
                pointer,
            )
            attributes = (integer * 13)(
                0x3033, 1, 0x3040, 4, 0x3024, 8, 0x3023, 8, 0x3022, 8, 0x3021, 8, 0x3038
            )
            count = integer()
            if (
                not egl.eglChooseConfig(
                    display, attributes, C.byref(config), 1, C.byref(count)
                )
                or not count.value
            ):
                raise RuntimeError("GLES2 pbuffer config is unavailable")
            attributes = (integer * 5)(0x3057, 16, 0x3056, 16, 0x3038)
            surface = egl.eglCreatePbufferSurface(display, config, attributes)
            if not surface:
                raise RuntimeError("EGL pbuffer creation failed")
        attributes = (integer * 3)(0x3098, 2, 0x3038)
        context = egl.eglCreateContext(display, config, None, attributes)
        if not context or not egl.eglMakeCurrent(display, surface, surface, context):
            raise RuntimeError("GLES2 context creation failed")
        bind(gl, "glGetString", [C.c_uint], C.c_char_p)
        result = {
            name: gl.glGetString(value).decode()
            for name, value in (
                ("vendor", 0x1F00),
                ("renderer", 0x1F01),
                ("version", 0x1F02),
            )
        }
        for name, arguments, returns in (
            ("glGenTextures", [integer, C.POINTER(C.c_uint)], None),
            ("glBindTexture", [C.c_uint] * 2, None),
            (
                "glTexImage2D",
                [
                    C.c_uint,
                    integer,
                    integer,
                    integer,
                    integer,
                    integer,
                    C.c_uint,
                    C.c_uint,
                    pointer,
                ],
                None,
            ),
            ("glGenFramebuffers", [integer, C.POINTER(C.c_uint)], None),
            ("glBindFramebuffer", [C.c_uint] * 2, None),
            ("glFramebufferTexture2D", [C.c_uint] * 4 + [integer], None),
            ("glCheckFramebufferStatus", [C.c_uint], C.c_uint),
            ("glCreateShader", [C.c_uint], C.c_uint),
            (
                "glShaderSource",
                [C.c_uint, integer, C.POINTER(C.c_char_p), pointer],
                None,
            ),
            ("glCompileShader", [C.c_uint], None),
            ("glGetShaderiv", [C.c_uint] * 2 + [C.POINTER(integer)], None),
            ("glCreateProgram", [], C.c_uint),
            ("glAttachShader", [C.c_uint] * 2, None),
            ("glBindAttribLocation", [C.c_uint] * 2 + [C.c_char_p], None),
            ("glLinkProgram", [C.c_uint], None),
            ("glGetProgramiv", [C.c_uint] * 2 + [C.POINTER(integer)], None),
            ("glUseProgram", [C.c_uint], None),
            ("glGenBuffers", [integer, C.POINTER(C.c_uint)], None),
            ("glBindBuffer", [C.c_uint] * 2, None),
            ("glBufferData", [C.c_uint, C.c_ssize_t, pointer, C.c_uint], None),
            (
                "glVertexAttribPointer",
                [C.c_uint, integer, C.c_uint, C.c_ubyte, integer, pointer],
                None,
            ),
            ("glEnableVertexAttribArray", [C.c_uint], None),
            ("glViewport", [integer] * 4, None),
            ("glDrawArrays", [C.c_uint, integer, integer], None),
            ("glReadPixels", [integer] * 4 + [C.c_uint] * 2 + [pointer], None),
            ("glGetError", [], C.c_uint),
        ):
            bind(gl, name, arguments, returns)
        texture, framebuffer, buffer = C.c_uint(), C.c_uint(), C.c_uint()
        gl.glGenTextures(1, C.byref(texture))
        gl.glBindTexture(0x0DE1, texture)
        gl.glTexImage2D(0x0DE1, 0, 0x1908, 16, 16, 0, 0x1908, 0x1401, None)
        gl.glGenFramebuffers(1, C.byref(framebuffer))
        gl.glBindFramebuffer(0x8D40, framebuffer)
        gl.glFramebufferTexture2D(0x8D40, 0x8CE0, 0x0DE1, texture, 0)
        if gl.glCheckFramebufferStatus(0x8D40) != 0x8CD5:
            raise RuntimeError("GLES framebuffer is incomplete")
        shaders = []
        for kind, source in (
            (0x8B31, b"attribute vec2 p; void main(){gl_Position=vec4(p,0.0,1.0);}"),
            (
                0x8B30,
                b"precision mediump float; void main(){gl_FragColor=vec4(1.0,0.0,0.0,1.0);}",
            ),
        ):
            shader = gl.glCreateShader(kind)
            gl.glShaderSource(shader, 1, C.byref(C.c_char_p(source)), None)
            gl.glCompileShader(shader)
            status = integer()
            gl.glGetShaderiv(shader, 0x8B81, C.byref(status))
            if not status.value:
                raise RuntimeError("GLES2 shader compilation failed")
            shaders.append(shader)
        program = gl.glCreateProgram()
        for shader in shaders:
            gl.glAttachShader(program, shader)
        gl.glBindAttribLocation(program, 0, b"p")
        gl.glLinkProgram(program)
        gl.glGetProgramiv(program, 0x8B82, C.byref(status))
        if not status.value:
            raise RuntimeError("GLES2 shader linking failed")
        gl.glUseProgram(program)
        vertices = (C.c_float * 6)(-1, -1, 3, -1, -1, 3)
        gl.glGenBuffers(1, C.byref(buffer))
        gl.glBindBuffer(0x8892, buffer)
        gl.glBufferData(0x8892, C.sizeof(vertices), vertices, 0x88E4)
        gl.glVertexAttribPointer(0, 2, 0x1406, 0, 0, None)
        gl.glEnableVertexAttribArray(0)
        gl.glViewport(0, 0, 16, 16)
        gl.glDrawArrays(4, 0, 3)
        pixel = (C.c_ubyte * 4)()
        gl.glReadPixels(8, 8, 1, 1, 0x1908, 0x1401, pixel)
        if gl.glGetError() or list(pixel) != [255, 0, 0, 255]:
            raise RuntimeError("GLES shader drawing/readback failed")
        software = (
            "llvmpipe",
            "softpipe",
            "swiftshader",
            "software",
            "swrast",
            "angle null",
        )
        return {
            "ok": True,
            **result,
            "hardware": not any(
                name in result["renderer"].lower() for name in software
            ),
        }
    finally:
        # This short-lived child owns all GL resources; destroying the context frees them.
        egl.eglMakeCurrent(display, None, None, None)
        if context:
            egl.eglDestroyContext(display, context)
        if surface:
            egl.eglDestroySurface(display, surface)
        egl.eglTerminate(display)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("android", "mesa"), required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(probe(args.platform)))
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
