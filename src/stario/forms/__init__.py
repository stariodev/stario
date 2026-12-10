"""HTML form submissions: text fields and uploaded files.

```python
from stario.forms import Form, UploadFile, read_form
```

`read_form` follows the same rules as `stario.datastar.read_signals`: the
method decides where the data is, limits are keyword arguments, and errors are
`RequestBodyError`. Use `read_form` for an HTML form (or a Datastar form
submit) and `read_signals` for Datastar signals. A file in a signal is a
base64 `FileSignal`; a file in a form is a streamed `UploadFile`.
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from . import (  # noqa: F401  (submodules, as attributes)
        _multipart,
        form,
        read,
    )
    from .form import Form, UploadFile
    from .read import read_form

# Every name loads on first use, and the package imports none of its
# submodules when it loads (see stario._lazy: no import cycle, no deadlock
# between threads).
install(
    globals(),
    {
        "Form": "stario.forms.form",
        "UploadFile": "stario.forms.form",
        "read_form": "stario.forms.read",
    },
    ("_multipart", "form", "read"),
)

__all__ = ["Form", "UploadFile", "read_form"]
