#!/usr/bin/env bash
# Build the OpenCV that glaremerge.html runs on, into web/.
#
#     tools/build_opencv.sh [folder to work in]
#
# Pyodide has one already, but built for size (-Oz) and without vector instructions, and
# a merge takes more than twice as long on it. This is the same source with -O3, SIMD and
# only the modules glaremerge needs, which also makes it less than half the download.
#
# Needed again only when the page moves to another Pyodide: change the versions below, the
# file's name in glaremerge.html, web/sw.js, and numpy's in glaremerge.html. Needs uv and
# about 5 GB; nothing is installed outside the folder. OpenCV is Apache 2, its Python
# packaging MIT; both licences are inside the wheel.
set -euo pipefail

PYODIDE=314.0.8 PYTHON=3.14 NUMPY=2.4.6 OPENCV=4.11.0.86
SOURCE=https://files.pythonhosted.org/packages/17/06/68c27a523103dad5837dc5b87e71285280c4f098c60e4fe8a8db6486ab09/opencv-python-$OPENCV.tar.gz
SHA=03d60ccae62304860d232272e4a4fda93c39d595780cb40b161b310244b736a4

web=$(cd "$(dirname "$0")/../web" && pwd)
work=$(mkdir -p "${1:-build-opencv}" && cd "${1:-build-opencv}" && pwd)
export XDG_CACHE_HOME=${XDG_CACHE_HOME:-$work/cache}      # the compiler goes here
cd "$work"

uv venv -q --clear --python $PYTHON venv
export VIRTUAL_ENV=$work/venv PATH=$work/venv/bin:$PATH
uv pip install -q pyodide-build==0.39.4 cmake==3.31.10 ninja==1.13.2 scikit-build==0.19.1 \
  distro==1.9.0 packaging==26.4 pip setuptools==79.0.1 wheel==0.45.1 numpy==$NUMPY
pyodide xbuildenv install $PYODIDE
pyodide xbuildenv install-emscripten
site=$work/venv/lib/python$PYTHON/site-packages
# pyodide-build puts its own flags last, so these can't be overruled from outside
sed -E -i.bak -e '/^    "(c|cxx|ld)flags": /s/-Oz/-O3 -msimd128/' \
  -e '/^    "ldflags": /s/SIDE_MODULE=1/SIDE_MODULE=2/' "$site/pyodide_build/config.py"
[ "$(grep -c -- '-O3 -msimd128' "$site/pyodide_build/config.py")" = 3 ] \
  || { echo "pyodide-build keeps its flags somewhere else now" >&2; exit 1; }

curl -fsSL "$SOURCE" -o src.tgz
echo "$SHA  src.tgz" | shasum -a 256 -c -
rm -rf src && mkdir src && tar xzf src.tgz -C src --strip-components 1
cd src
sed -i.bak "/setuptools==59/s/.*/  \"setuptools\",/" pyproject.toml

include=$(pyodide config get python_include_dir)
off() { for x; do printf -- '-D%s=OFF ' "$x"; done; }
export ENABLE_HEADLESS=1 CMAKE_BUILD_PARALLEL_LEVEL=${JOBS:-6}
# world, highgui and videoio are not used, but the Python module won't build without
CMAKE_ARGS="-DPYTHON3_INCLUDE_PATH=$include -DPYTHON3_LIBRARY=$include/../libpython$PYTHON.a \
  -DPYTHON3_VERSION_MAJOR=${PYTHON%.*} -DPYTHON3_VERSION_MINOR=${PYTHON#*.} \
  -DPYTHON3_NUMPY_INCLUDE_DIRS=$site/numpy/_core/include -DPYTHON3_LIMITED_API=ON \
  -DPYTHON3_EXECUTABLE=python -DPYTHON_DEFAULT_EXECUTABLE=python \
  -DOPENCV_PYTHON_SKIP_LINKER_EXCLUDE_LIBS=TRUE -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_LIST=core,imgproc,imgcodecs,flann,features2d,calib3d,video,videoio,highgui,python3,world \
  -DBUILD_opencv_world=ON -DCPU_BASELINE= -DCPU_DISPATCH= -DCV_ENABLE_INTRINSICS=ON \
  -DWITH_JPEG=ON -DBUILD_JPEG=ON -DBUILD_ZLIB=ON \
  $(off CV_TRACE ENABLE_PIC BUILD_SHARED_LIBS ENABLE_LIBJPEG_TURBO_SIMD WITH_PTHREADS_PF \
    WITH_PNG WITH_WEBP WITH_TIFF WITH_OPENJPEG WITH_JASPER WITH_OPENEXR BUILD_OPENEXR \
    WITH_IMGCODEC_HDR WITH_IMGCODEC_SUNRASTER WITH_IMGCODEC_PXM WITH_IMGCODEC_PFM \
    WITH_OPENCL WITH_ITT WITH_IPP WITH_LAPACK WITH_EIGEN WITH_ADE WITH_PROTOBUF WITH_QUIRC \
    WITH_OPENVX WITH_TBB WITH_FFMPEG WITH_GSTREAMER WITH_V4L WITH_1394 WITH_VTK \
    WITH_AVFOUNDATION BUILD_WASM_INTRIN_TESTS BUILD_opencv_js BUILD_opencv_apps)"
export CMAKE_ARGS
# (named twice, because a single name is refused)
build() { pyodide build --exports PyInit_cv2,PyInit_cv2 -n -x -o "$work/dist" .; }
build

# What that links is hollow: nothing asks for PyInit_cv2, so all of OpenCV is dropped as
# unused. Link it again saying so, and have the wheel packed again round the result.
set +eu                    # its own script would not survive them
source "$(pyodide config get emsdk_dir)/emsdk_env.sh"
set -eu
(cd _skbuild/*/cmake-build
 so=$(ls lib/python3/cv2*.so)
 link=$(ninja -t commands $so | tail -1)
 link=${link#: && } link=${link% && :}
 eval "$link -sEXPORTED_FUNCTIONS=_PyInit_cv2")
build

wheel=$(ls "$work"/dist/opencv_python-*.whl)
[ "$(wc -c < "$wheel")" -gt 3000000 ] || { echo "$wheel is hollow" >&2; exit 1; }
cp "$wheel" "$web/"
ls -l "$web/$(basename "$wheel")"
