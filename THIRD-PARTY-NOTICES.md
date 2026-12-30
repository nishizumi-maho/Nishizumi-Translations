# Third-party notices

Nishizumi Translations itself is MIT licensed, see [LICENSE](LICENSE). It is built on the work below.

The installed app has the full licence texts in its `licenses` folder.

## Included in the packaged app

| Component | Licence | Used for |
| --- | --- | --- |
| [Python](https://www.python.org/) | PSF-2.0 | Runs the app |
| [Qt 6](https://www.qt.io/) and [PySide6](https://doc.qt.io/qtforpython/) | LGPL-3.0 | The window |
| [SudachiPy](https://github.com/WorksApplications/sudachi.rs) | Apache-2.0 | Splitting and reading Japanese for romaji |
| [SudachiDict](https://github.com/WorksApplications/SudachiDict) | Apache-2.0, with data from UniDic (BSD-3-Clause) | Its dictionary |
| [BudouX](https://github.com/google/budoux) | Apache-2.0 | Line breaks between phrases |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) | MIT, with the Silero VAD model (MIT) | Speech recognition on the processor and NVIDIA cards |
| [CTranslate2](https://github.com/OpenNMT/CTranslate2) | MIT, with oneDNN (Apache-2.0), the Intel OpenMP runtime and the NVIDIA cuDNN loader (both proprietary, redistributable) | Runs its models |
| [tokenizers](https://github.com/huggingface/tokenizers), [huggingface_hub](https://github.com/huggingface/huggingface_hub), hf-xet | Apache-2.0 | Used by faster-whisper |
| [ONNX Runtime](https://onnxruntime.ai/) | MIT | Voice detection |
| [NumPy](https://numpy.org/) | BSD-3-Clause and others | Audio data |
| [Typer](https://typer.tiangolo.com/), [Rich](https://github.com/Textualize/rich), [truststore](https://github.com/sethmlarson/truststore), [tomli-w](https://github.com/hukkin/tomli-w) and what they need | MIT, BSD, PSF-2.0, MPL-2.0 (tqdm) | Command line, certificates, settings |
| [PyInstaller](https://pyinstaller.org/) boot loader | GPL-2.0 with an exception for packaged programs | Starts the packaged app |

Qt and PySide6 are used unchanged and are separate files in the `_internal` folder, so you may replace them with builds of your own. Their source code is at [download.qt.io](https://download.qt.io/official_releases/), and Qt lists [the work it contains](https://doc.qt.io/qt-6/licenses-used-in-qt.html).

Installing from source also brings [PyAV](https://github.com/PyAV-Org/PyAV) (BSD-3-Clause), which faster-whisper asks for. Its Windows build contains GPL codecs. This app does not use it, and the installer leaves it out.

## Downloaded when you ask for it

These come straight from their publishers and are not part of the package.

| Component | Licence | Source |
| --- | --- | --- |
| [FFmpeg](https://ffmpeg.org/) | GPL-3.0 | [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds), [evermeet.cx](https://evermeet.cx/ffmpeg/) on macOS |
| [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and [llama.cpp](https://github.com/ggml-org/llama.cpp) | MIT | Their GitHub releases |
| [Silero VAD](https://github.com/snakers4/silero-vad) | MIT | [ggml-org/whisper-vad](https://huggingface.co/ggml-org/whisper-vad) |
| NVIDIA cuBLAS | NVIDIA proprietary | [PyPI](https://pypi.org/project/nvidia-cublas-cu12/) |
| Speech models | See each model's entry on the Components page | Hugging Face |
| [Tencent Hy-MT3](https://huggingface.co/tencent/Hy-MT3-7B-GGUF) | Apache-2.0 | Hugging Face |

Parts of the key storage and of the download code come from [LyricLoom](https://github.com/nishizumi-maho/lyricloom), by the same author.
