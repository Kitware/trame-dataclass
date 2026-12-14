import asyncio
import contextlib
import inspect
import sys
import types
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, ForwardRef, Union, get_args, get_origin

from loguru import logger
from trame_common.obj import mcp as mcp_options
from trame_common.obj.mcp import MCPExposable
from trame_common.utils.ids import next_id as _next_id

from trame_dataclass import module as dataclass_module
from trame_dataclass.widgets.dataclass import Provider

try:
    from typing_extensions import evaluate_forward_ref
except ModuleNotFoundError:
    from typing import evaluate_forward_ref

# -----------------------------------------------------------------------------
# Instances, by id (ids come from trame-common, shared with trame components)
# -----------------------------------------------------------------------------
INSTANCES = weakref.WeakValueDictionary()


# -----------------------------------------------------------------------------
# Internal type definition
# -----------------------------------------------------------------------------

WatcherCallback = Callable[[Any], None | Awaitable[None]]

# -----------------------------------------------------------------------------
# Custom Exception
# -----------------------------------------------------------------------------


class WatcherExecution(Exception):
    """Raised when an async watcher callback raises an unhandled exception."""


# -----------------------------------------------------------------------------
# Internal classes
# -----------------------------------------------------------------------------


@dataclass
class Watcher:
    id: int
    args: Sequence[str]
    dependency: set[str]
    callback: WatcherCallback
    sync: bool
    bg_tasks: set[asyncio.Task] = field(default_factory=set)

    def trigger(
        self,
        obj,
        dirty: set[str] | None = None,
        sync: bool = False,
        eager: bool = False,
    ):
        if self.sync != sync and not eager:
            return None

        if dirty is None or self.dependency & dirty:
            args = [getattr(obj, name) for name in self.args]
            coroutine = self.callback(*args)
            if inspect.isawaitable(coroutine):
                bg_task = asyncio.create_task(coroutine)
                self.bg_tasks.add(bg_task)
                bg_task.add_done_callback(handle_task_result)
                bg_task.add_done_callback(self.bg_tasks.discard)
                return bg_task

        return None


def handle_task_result(task: asyncio.Task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass  # Task cancellation should not be logged as an error.
    except Exception as e:  # pylint: disable=broad-except
        logger.exception(e)
        raise WatcherExecution() from e


def check_loop_status():
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def can_be_decorated(x):
    return inspect.ismethod(x) or inspect.isfunction(x)


def _save_field(name, src, dst, encoder=None):
    value = getattr(src, name)

    if encoder:
        value = encoder(value)

    if name not in dst or dst[name] != value:
        dst[name] = value
        return True

    return False


def _setup_class_fields(owner):
    # set
    for key in [
        "FIELD_NAMES",
        "DATACLASS_NAMES",
        "CLIENT_NAMES",
        "CLIENT_ONLY_NAMES",
        "CLIENT_DEEP_REACTIVE",
    ]:
        if key not in owner.__dict__:
            parent_set = getattr(owner, key, set())
            setattr(owner, key, set(parent_set))

    # dict
    for key in ["ENCODERS", "TYPE_CHECKING"]:
        if key not in owner.__dict__:
            parent_dict = getattr(owner, key, {})
            setattr(owner, key, dict(parent_dict))


def check_forward_ref(ref_name):
    with contextlib.suppress(ValueError):
        for i in range(5, 15):
            frame = sys._getframe(i)
            globals_dict, locals_dict = frame.f_globals, frame.f_locals
            with contextlib.suppress(NameError):
                res = evaluate_forward_ref(
                    ref_name,
                    globals=globals_dict,
                    locals=locals_dict,
                )
                logger.debug("ForwardRef {} resolved at level {}", ref_name, i)
                return res

    return None


# -----------------------------------------------------------------------------
# Dataclass builder
# -----------------------------------------------------------------------------
class FieldEncoder:
    """Pair of encoder/decoder callables for a field that requires custom serialization.

    The encoder converts the Python value to a JSON-serializable form for client transport;
    the decoder reconstructs the Python value from the received JSON data.
    """

    def __init__(self, encoder, decoder):
        self.encoder = encoder
        self.decoder = decoder


class TypeValidation(Enum):
    """Controls how type mismatches are handled when a field value is set.

    - ``STRICT``: raises ``TypeError`` immediately on mismatch.
    - ``WARNING``: logs a warning but allows the assignment.
    - ``SKIP``: performs no type checking.
    """

    STRICT = auto()
    WARNING = auto()
    SKIP = auto()


class TypeChecker:
    """Validates field values against a declared type annotation at assignment time.

    Supports plain types, generic aliases (e.g. ``list[int]``), union types, and
    forward references (string annotations resolved lazily from the call-stack frame).
    """

    def __init__(self, type_def, validation_level: TypeValidation):
        self._type_def = ForwardRef(type_def) if isinstance(type_def, str) else type_def
        self._validation = validation_level
        self._attr_name = None

    @property
    def type_def(self):
        """Resolved type definition; evaluates ``ForwardRef`` lazily on first access."""
        if isinstance(self._type_def, ForwardRef):
            eval_type = check_forward_ref(self._type_def)
            if eval_type is None:
                return None
            self._type_def = eval_type
        return self._type_def

    @property
    def is_union_type(self):
        """Return ``True`` when the declared type is a union (e.g. ``int | None``)."""
        return get_origin(self.type_def) is Union or isinstance(
            self.type_def, types.UnionType
        )

    @property
    def union_types(self):
        """Return the individual types that form a union annotation."""
        return get_args(self.type_def)

    @property
    def main_type(self):
        """Return the primary (non-None) concrete type used for ``isinstance`` checks."""
        if self.is_union_type:
            raw_type = next(iter(self.union_types))
            return get_origin(raw_type) or raw_type

        type_validation = self.type_def
        type_validation = get_origin(type_validation) or type_validation
        if type_validation in (Union, types.UnionType):
            type_validation = get_args(type_validation)[0]

        return get_origin(type_validation) or type_validation

    def name(self, attribute_name):
        """Attach the attribute name used in error/warning messages; returns ``self``."""
        self._attr_name = attribute_name
        return self

    def validate(self, instance, value):
        """Check *value* against the declared type; raise or warn per the validation level."""
        if (
            self._validation in {TypeValidation.STRICT, TypeValidation.WARNING}
            and value is not None
            and not isinstance(value, self.main_type)
        ):
            if self.is_union_type:
                for local_type in self.union_types:
                    if isinstance(value, get_origin(local_type) or local_type):
                        return
            elif isinstance(value, self.main_type):
                return

            msg = f"{self._attr_name} must be {self.type_def} instead of {type(value)} for class {instance.__class__}"
            if self._validation == TypeValidation.STRICT:
                raise TypeError(msg)

            logger.warning(msg)


class StateDataModel(MCPExposable):
    """Base class for reactive data models that synchronize state between server and client.

    Declare fields as class-level descriptors (``Sync``, ``ServerOnly``, ``ClientOnly``) to
    define which data is shared and in which direction.  When a field value changes the model
    automatically schedules a flush to push the delta to all connected clients.

    Example::

        class MyModel(StateDataModel):
            count: int = Sync(int, default=0)
            label: str = Sync(str, default="")

        model = MyModel(trame_server=server)
        model.count = 42  # triggers async push to client

    Agents (MCP) see a model class when it declares something: the ``mcp=``
    class keyword, a field's ``mcp=`` value, or the ``@mcp.method``,
    ``@mcp.property`` and ``@mcp.constructor`` markers. The keyword takes
    True (every field by mode: ``Sync`` writable, ``ClientOnly`` read-only,
    ``ServerOnly`` only when marked; methods only when marked), False
    (hidden), or a dict of ``description``, ``all_fields``, ``all_methods``,
    ``properties``, ``methods`` and ``constructor``.
    """

    _mcp_api_packages = ("trame_dataclass",)

    def __init_subclass__(cls, mcp=None, **kwargs):
        label = f"{cls.__name__}(mcp=...)"
        common, own = _model_declaration(label, mcp)
        _check_model_markers(cls)
        _check_server_only(cls, common, label)
        super().__init_subclass__(mcp=common, **kwargs)
        if own is not None:
            setattr(cls, _MODEL_KEYWORD_ATTR, own)

    def __init__(self, trame_server=None, enable_collaboration=False, **kwargs):
        """Initialize the model, apply defaults, and register with the server if provided.

        Args:
            trame_server: trame server instance to register this model with.
            enable_collaboration: when ``True``, incoming client edits are not stored in
                ``_client_state`` before being decoded, allowing multi-user collaboration
                scenarios where the authoritative state lives elsewhere.
            **kwargs: initial field values applied via :meth:`update`.
        """
        self.__id = _next_id()
        self.__trame_server = trame_server

        # Register all instances
        INSTANCES[self.__id] = self

        self._enable_collaboration = enable_collaboration
        self._server_state = {}
        self._client_state = {}
        self._dirty_set = set()
        self._watchers = []
        self._next_watcher_id = 1
        self._pending_task = None
        self._pending_sync_tasks = []
        self._flush_impl = None
        self._subscriptions = []

        # Apply defaults
        for name in self.FIELD_NAMES:
            getattr(self, name)

        # initialize fields from kwargs
        self.update(**kwargs)

        # register to server
        if self.server is not None:
            self.server.enable_module(dataclass_module, version="v2")
            if self.server.running:
                # register protocol directly
                self._register_server()
            else:
                # wait for server to be ready
                self.server.controller.on_server_ready.add(
                    weakref.WeakMethod(self._register_server)
                )

        # check decorated methods
        for k in inspect.getmembers(self.__class__, can_be_decorated):
            fn = getattr(self, k[0])

            # Handle @watch
            if "_watch" in fn.__dict__:
                field_names, kwargs = fn.__dict__["_watch"]
                self._subscriptions.append(self.watch(field_names, fn, **kwargs))

    @classmethod
    def generate_gui(cls, trame_server=None) -> str:  # noqa: ARG003
        """Return the Vue template string for this model's auto-generated GUI.

        Override in a subclass to produce a dynamic template (e.g. one that
        depends on server-side configuration).  The default implementation
        returns the class-level ``TEMPLATE`` attribute, or an empty string.
        """
        return getattr(cls, "TEMPLATE", "")

    @classmethod
    def mcp_describe(cls, declare=None, /, **options):
        """Set what agents see of this model class, when it comes from another
        library, with the options of the ``mcp=`` class keyword, or False to hide
        it. The settings apply to the whole process and to subclasses, and only
        one call per class may change them.

        Every call returns the class's effective options as plain data;
        ``server.mcp.describe(cls)`` shows what agents see.
        """
        if declare is not None and options:
            msg = "mcp_describe() takes True, False or options, not both"
            raise TypeError(msg)
        value = declare if declare is not None else (options or None)
        label = f"{cls.__name__}.mcp_describe()"
        common, own = _model_declaration(label, value)
        _check_server_only(cls, common, label)
        if isinstance(common, dict):
            result = super().mcp_describe(**common)
        else:
            result = super().mcp_describe(common)
        if own is not None:
            setattr(cls, _MODEL_DESCRIBED_ATTR, own)
            mcp_options.changed()
        return {**result, **mcp_model_options(cls)}

    # What agents (MCP) see of fields (MCPExposable's hooks)

    @classmethod
    def _mcp_field_names(cls):
        return tuple(getattr(cls, "FIELD_NAMES", ()))

    @classmethod
    def _mcp_fields(cls):
        from trame_dataclass import mcp  # noqa: PLC0415 (it imports this module)

        return mcp.fields(cls)

    async def _mcp_settle(self):
        await self.completion()

    # Values agents read and write, converted as the client's are (the
    # defaults in MCPExposable leave a value as it is)

    @classmethod
    def _mcp_encode_field(cls, name, value):
        """``value`` of field ``name`` as agents read it: as the client gets
        it, through the field's ``FieldEncoder``."""
        from trame_dataclass import mcp  # noqa: PLC0415 (it imports this module)

        convert = mcp.converter(cls, name)
        return value if convert is None else convert.encoder(value)

    @classmethod
    def _mcp_decode_field(cls, name, value):
        """``value`` that an agent gives field ``name``, decoded as the
        client's values are, through the field's ``FieldEncoder``."""
        from trame_dataclass import mcp  # noqa: PLC0415 (it imports this module)

        convert = mcp.converter(cls, name)
        return value if convert is None else convert.decoder(value)

    def _register_server(self, **_):
        self.server.protocol_call("trame.dataclass.register", self)

    def register_flush_implementation(self, push_function):
        """Set the low-level callable used to push state deltas to the client.

        Called automatically by the protocol layer; should not be needed in application code.
        """
        self._flush_impl = push_function

    def update(self, **kwargs):
        """Set multiple fields at once; silently ignores keys that are not declared fields."""
        for key in self.FIELD_NAMES & set(kwargs.keys()):
            setattr(self, key, kwargs[key])

    def _on_dirty(self):
        dirty_copy = set(self._dirty_set)

        self._notify_watcher(dirty_copy, sync=True)
        if self._pending_task is None and check_loop_status():
            self._pending_task = asyncio.create_task(self._async_update(dirty_copy))
            self._pending_task.add_done_callback(handle_task_result)

            # only clear if you know that the dirty copy will be processed
            # otherwise wait for completion to pickup the dirty left over.
            self._dirty_set.clear()

        if not check_loop_status():
            # need to clear dirty if async is out of the picture
            self._dirty_set.clear()

    def _notify_watcher(self, dirty_set: set[str] | None = None, sync=False):
        if dirty_set is None:
            dirty_set = set(self._dirty_set)

        for w in self._watchers:
            bg_task = w.trigger(self, dirty_set, sync=sync)
            if bg_task:
                self._pending_sync_tasks.append(bg_task)

    async def _async_update(self, dirty_set: set[str]):
        self._notify_watcher(dirty_set, sync=False)
        self.flush(dirty_set)

        # wait for any pending completion
        while len(self._pending_sync_tasks):
            pending_tasks = [t for t in self._pending_sync_tasks if not t.done()]
            self._pending_sync_tasks.clear()
            await asyncio.wait(pending_tasks, return_when=asyncio.ALL_COMPLETED)

        self._pending_task = None

        # reschedule ourself if remaining dirty
        if self._dirty_set and check_loop_status():
            dirty_set = set(self._dirty_set)
            self._dirty_set.clear()

            self._pending_task = asyncio.create_task(self._async_update(dirty_set))
            self._pending_task.add_done_callback(handle_task_result)

    def clear_watchers(self):
        """Remove all registered watcher callbacks from this instance."""
        self._watchers.clear()

    def new_instance(self):
        """Create a new, independent instance of the same model class using the same server."""
        return self.__class__(trame_server=self.server)

    async def completion(self):
        """Await until all in-flight async flush/watcher tasks have finished."""
        while self._pending_task is not None:
            await self._pending_task

    def watch(
        self,
        field_names: Sequence[str],
        callback_func: WatcherCallback,
        sync: bool = False,
        eager: bool = False,
    ) -> Callable:
        """Register a callback to be called when one or more fields change.

        Args:
            field_names (list[str]): Name(s) of the field(s) to watch.
            callback_func (callable): Callback function to be called when the field(s) change.
            sync (bool): Whether to execute the callback synchronously. By default this get triggered asynchronously.
            eager (bool): Whether to execute the callback immediately after registration.

        Returns:
            callable: Unwatch function to unregister the callback.
        """
        watcher = Watcher(
            self._next_watcher_id, field_names, set(field_names), callback_func, sync
        )
        self._next_watcher_id += 1
        self._watchers.append(watcher)

        def unwatch():
            self._watchers.remove(watcher)

        if eager:
            watcher.trigger(self, eager=eager)

        return unwatch

    def provide_as(self, name, always=False) -> Provider:
        """Register a data provider to be used by the client.

        Args:
            name (str): Name of the data variable that will be available within the nested scope.
            always (bool): Set it to true if you want the template to always be displayed even if the data is not fully loaded.
        Returns:
            widget: instance of the widget to put within your UI definition."""
        instance = (f"'{self._id}'",)
        return Provider(name=name, instance=instance, always=always)

    @property
    def server(self):
        """The trame server this model is registered with, or ``None`` if unbound."""
        return self.__trame_server

    @server.setter
    def server(self, v):
        if self.__trame_server != v:
            self.__trame_server = v
            if v:
                v.enable_module(dataclass_module, version="v2")
                self._register_server()

    @property
    def client_state(self):
        """Return the full JSON-serializable state dict sent to the client.

        Applies any registered encoders and ensures all ``CLIENT_NAMES`` fields are
        populated, including ones that were dirtied since the last flush.
        """
        # Make sure the client_state is fully filled
        dirty = set(self._dirty_set)
        for name in self.CLIENT_NAMES:
            if name in dirty or name not in self._client_state:
                convert = self.ENCODERS.get(name)
                if convert:
                    _save_field(name, self, self._client_state, convert.encoder)
                else:
                    _save_field(name, self, self._client_state)

        return self._client_state

    def update_from_client_state(self, partial_state):
        """Apply a partial state dict received from the client back to server-side fields.

        Decodes values using registered decoders before assignment.  When collaboration
        mode is disabled the raw client values are also cached in ``_client_state`` to
        avoid a spurious round-trip on the next flush.
        """
        encoders = self.ENCODERS
        for k, v in partial_state.items():
            if not self._enable_collaboration:
                self._client_state[k] = v

            convert = encoders.get(k)
            if convert:
                setattr(self, k, convert.decoder(v))
            else:
                setattr(self, k, v)

    @property
    def _id(self):
        return self.__id

    def dirty(self, *keys):
        """Mark one or more fields as dirty and immediately trigger watchers and a flush.

        Useful when a mutable field (e.g. a list or dict) is mutated in-place and the
        descriptor's ``__set__`` is never called, so the change would otherwise go unnoticed.
        """
        self._dirty_set.update(keys)
        self._on_dirty()

    def flush(self, dirty_set: set[str] | None = None, force_push=False):
        """Push pending state changes to the client over the network.

        Args:
            dirty_set: explicit set of field names to flush; defaults to the current
                internal dirty set and clears it afterwards.
            force_push: when ``True``, re-sends all fields in *dirty_set* even if their
                encoded value has not changed since the last flush.
        """
        if self._flush_impl is None:
            return

        if dirty_set is None:
            dirty_set = set(self._dirty_set)
            self._dirty_set.clear()
        else:
            for name in dirty_set:
                self._dirty_set.discard(name)

        key_to_send = list(dirty_set & self.CLIENT_NAMES)
        modified_keys = []
        for name in key_to_send:
            encoder = None
            if name in self.ENCODERS:
                encoder = self.ENCODERS[name].encoder

            if _save_field(name, self, self._client_state, encoder):
                modified_keys.append(name)

        if force_push:
            modified_keys = list(key_to_send)

        # Send data over the network
        if modified_keys:
            msg = {
                "id": self._id,
                "state": {k: self._client_state[k] for k in modified_keys},
            }
            self._flush_impl(msg)


# -----------------------------------------------------------------------------
# Agents (MCP)
# -----------------------------------------------------------------------------
MCP_FIELD_OPTIONS = ("description", "read_only", "schema")


def _field_mcp_option(value, needs_read_only):
    """A field's ``mcp=`` value as None, False or a dict of options."""
    if value is None or value is False:
        return value
    if value is True:
        value = {}
    elif isinstance(value, str):
        value = {"description": value}
    elif isinstance(value, dict):
        unknown = sorted(set(value) - set(MCP_FIELD_OPTIONS))
        if unknown:
            msg = f"mcp: unknown options {unknown}, allowed: {list(MCP_FIELD_OPTIONS)}"
            raise ValueError(msg)
        value = dict(value)
        if "read_only" in value and not isinstance(value["read_only"], bool):
            msg = "mcp: read_only must be True or False"
            raise TypeError(msg)
        if "schema" in value and not isinstance(value["schema"], dict):
            msg = "mcp: schema must be a dict of JSON Schema keywords"
            raise TypeError(msg)
    else:
        msg = f"mcp must be True, False, a description or a dict, got {value!r}"
        raise TypeError(msg)
    if needs_read_only and "read_only" not in value:
        msg = (
            "A ServerOnly field exposed to agents must state read_only=True or "
            "False: mcp={'read_only': ...}"
        )
        raise ValueError(msg)
    return value


def _check_server_only(cls, value, label):
    """A ServerOnly field listed in ``properties`` must state read_only."""
    layer = mcp_options.normalize_options(value, label)
    if not isinstance(layer, dict):
        return
    server_only = getattr(cls, "FIELD_NAMES", set()) - getattr(
        cls, "CLIENT_NAMES", set()
    )
    for name, options in layer.get("properties", {}).items():
        if name in server_only and options is not False and "read_only" not in options:
            msg = (
                f"{cls.__name__}.{name} is a ServerOnly field: listing it requires "
                f"read_only=True or False"
            )
            raise ValueError(msg)


# What a model class declares besides the options every class has
MCP_MODEL_OPTIONS = ("all_fields",)
_MODEL_KEYWORD_ATTR = "_trame_mcp_model_keyword"
_MODEL_DESCRIBED_ATTR = "_trame_mcp_model_described"


def _model_declaration(label, value):
    """``value``, a model class's ``mcp=`` keyword or ``mcp_describe()``
    declaration, as ``(common, own)``: the part trame-common handles, and
    the model's own options (``all_fields``) or None."""
    if value is None or value is False:
        return value, None
    if value is True:  # every field, by mode
        return True, {"all_fields": True}
    allowed = (*mcp_options.CLASS_OPTIONS, *MCP_MODEL_OPTIONS)
    if not isinstance(value, dict):
        msg = f"{label} must be True, False or a dict of {list(allowed)}, got {value!r}"
        raise TypeError(msg)
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        msg = f"{label}: unknown options {unknown}, allowed: {list(allowed)}"
        raise ValueError(msg)
    own = {}
    if value.get("all_fields") is not None:
        if not isinstance(value["all_fields"], bool):
            msg = f"{label}: all_fields must be True or False"
            raise TypeError(msg)
        own["all_fields"] = value["all_fields"]
    common = {k: v for k, v in value.items() if k not in MCP_MODEL_OPTIONS}
    # Options of its own still declare the class
    return (common if common or not own else True), (own or None)


def _check_model_markers(cls):
    """Reject first-class tools on a model: they are for components built
    once."""
    for name, _, _ in mcp_options.first_class_members(cls):
        msg = (
            f"{cls.__name__}.{name}: @mcp.tool, @mcp.resource and @mcp.prompt "
            f"are for components built once; a model's methods use @mcp.method"
        )
        raise TypeError(msg)


def mcp_model_options(cls):
    """
    The model's own options, combined like the options every class has:
    ``all_fields``, from the base classes down, looking on each class at its
    keyword, then its ``mcp_describe()``.
    """
    all_fields = False
    for klass in reversed(cls.__mro__):
        own = vars(klass)
        for layer in (own.get(_MODEL_KEYWORD_ATTR), own.get(_MODEL_DESCRIBED_ATTR)):
            if layer is not None and "all_fields" in layer:
                all_fields = layer["all_fields"]
    return {"all_fields": all_fields}


# -----------------------------------------------------------------------------
# Generic encoder/decoder
# -----------------------------------------------------------------------------


def encode_dataclass_item(item):
    if item is None:
        return None
    return item._id


def decode_dataclass_item(item):
    # print("decode_dataclass_item", item)
    if item is None:
        return None
    return get_instance(item)


def encode_dataclass_list(items):
    if items is None:
        return None
    # print("encode list", items)
    return [item._id for item in items]


def decode_dataclass_list(items):
    # print("decode_dataclass_list", items)
    if items is None:
        return None
    # print("decode list", items)
    return list(map(get_instance, items))


def decode_dataclass_set(items):
    # print("decode_dataclass_list", items)
    if items is None:
        return None
    # print("decode list", items)
    return set(map(get_instance, items))


def encode_set(items):
    if items is None:
        return None
    return list(items)


def decode_set(items):
    if items is None:
        return None
    return set(items)


def encode_dataclass_dict(data):
    if data is None:
        return None
    return {k: v._id for k, v in data.items()}


def decode_dataclass_dict(data):
    # print("decode_dataclass_dict", data)
    if data is None:
        return None
    return {k: get_instance(v) for k, v in data.items()}


# -----------------------------------------------------------------------------
# Public API
# -----------------------------------------------------------------------------
__all__ = [
    "ClientOnly",
    "FieldEncoder",
    "ServerOnly",
    "StateDataModel",
    "Sync",
    "TypeChecker",
    "TypeValidation",
    "copy",
    "get_instance",
    "watch",
]


def get_instance(instance_id: str):
    """Return the live ``StateDataModel`` instance for the given ID, or ``None`` if collected.

    IDs are short-lived: once the Python object is garbage-collected the ID becomes invalid.
    This function is primarily used by decoders that receive an ID from the client.
    """
    # print(f"get_instance({instance_id})")
    # print(" => ", INSTANCES[instance_id])
    return INSTANCES.get(instance_id)


class ServerOnly:
    """Descriptor for a field that exists only on the server (never sent to the client).

    Use this for derived values, configuration, or heavyweight objects that should
    not be serialized.  The field participates in watchers but is excluded from any synchronization.

    Args:
        _type: the Python type annotation (used for type-checking).
        default: default value or zero-argument callable returning the default.
        convert: optional :class:`FieldEncoder` for custom serialization (rarely needed
            for server-only fields).
        has_dataclass: ``True`` when the value holds a :class:`StateDataModel` instance
            or a container of them; automatically sets up the appropriate encoder/decoder.
        client_deep_reactive: reserved for subclass ``Sync`` — ignored here.
        type_checking: how type mismatches are reported (default: ``WARNING``).
        mcp: what agents see of the field. None follows the class, True/False
            expose/hide it, a string exposes it with that description, and a
            dict of ``description``, ``read_only`` and ``schema`` (JSON Schema
            keywords enforced on every agent write) sets options. Agents may
            write a ``Sync`` field and only read a ``ClientOnly`` one; a
            ``ServerOnly`` field must state ``read_only``.
    """

    _MCP_NEEDS_READ_ONLY = True  # a ServerOnly field has no access to default to

    def __init__(
        self,
        _type,
        default=None,
        convert: FieldEncoder = None,
        has_dataclass: bool = False,
        client_deep_reactive: bool = False,
        type_checking: TypeValidation = TypeValidation.WARNING,
        mcp=None,
    ):
        self._mcp = _field_mcp_option(mcp, self._MCP_NEEDS_READ_ONLY)
        self._type_checker = TypeChecker(_type, type_checking)
        self._client_deep_reactive = client_deep_reactive
        self._default = default
        self._convert = convert
        self._has_dataclass = has_dataclass

        if has_dataclass:
            encoder = None
            decoder = None

            if self._type_checker.main_type is list:
                encoder = encode_dataclass_list
                decoder = decode_dataclass_list
            elif self._type_checker.main_type is set:
                encoder = encode_dataclass_list
                decoder = decode_dataclass_set
            elif self._type_checker.main_type is dict:
                encoder = encode_dataclass_dict
                decoder = decode_dataclass_dict
            else:
                encoder = encode_dataclass_item
                decoder = decode_dataclass_item

            self._convert = FieldEncoder(encoder, decoder)

        if not self._convert and self._type_checker.main_type is set:
            self._convert = FieldEncoder(encode_set, decode_set)

    def __set_name__(self, owner, name):
        _setup_class_fields(owner)
        self._name = name
        owner.TYPE_CHECKING[name] = self._type_checker.name(name)
        owner.FIELD_NAMES.add(name)

    def __get__(self, instance, owner):
        if self._name not in instance._server_state:
            instance._server_state[self._name] = (
                self._default() if callable(self._default) else self._default
            )
        return instance._server_state.get(self._name)

    def __set__(self, instance, value):
        instance.TYPE_CHECKING[self._name].validate(instance, value)
        if instance._server_state.get(self._name) != value:
            instance._dirty_set.add(self._name)
            instance._server_state[self._name] = value
            instance._on_dirty()


class Sync(ServerOnly):
    """Descriptor for a field that is synchronized between server and client in both directions.

    Set ``client_deep_reactive=True`` when the value is a nested object that the client
    template needs to observe at a property level (e.g. a reactive list of objects).
    """

    _MCP_NEEDS_READ_ONLY = False

    def __set_name__(self, owner, name):
        _setup_class_fields(owner)

        if self._client_deep_reactive:
            owner.CLIENT_DEEP_REACTIVE.add(name)

        if self._has_dataclass:
            owner.DATACLASS_NAMES.add(name)

        if self._convert:
            owner.ENCODERS[name] = self._convert

        self._name = name
        owner.TYPE_CHECKING[name] = self._type_checker.name(name)
        owner.FIELD_NAMES.add(name)
        owner.CLIENT_NAMES.add(name)


class ClientOnly(ServerOnly):
    """Descriptor for a field that is synchronized from server to client only.

    The server can read and write the field, and changes are pushed to the client.
    Client-side edits are intentionally not propagated back to the server.

    Use this when client-side reactivity is needed but the server does not need to be
    kept in sync — e.g. fast-paced updates like mouse location tracking for local
    tooltip positioning.

    Inherits all constructor parameters from :class:`ServerOnly`.
    """

    _MCP_NEEDS_READ_ONLY = False

    def __set_name__(self, owner, name):
        _setup_class_fields(owner)

        if self._client_deep_reactive:
            owner.CLIENT_DEEP_REACTIVE.add(name)

        self._name = name
        owner.TYPE_CHECKING[name] = self._type_checker.name(name)
        owner.FIELD_NAMES.add(name)
        owner.CLIENT_NAMES.add(name)
        owner.CLIENT_ONLY_NAMES.add(name)


def watch(*args, **kwargs):
    """Method decorator that registers the decorated method as a field watcher.

    Pass the field name(s) to observe as positional arguments.  Additional keyword
    arguments (``sync``, ``eager``) are forwarded to :meth:`~StateDataModel.watch`.

    Example::

        class MyModel(StateDataModel):
            count = Sync(int, default=0)

            @watch("count")
            def on_count_change(self, count):
                print(f"count changed to {count}")
    """

    def decorate(f):
        f._watch = (tuple(args), kwargs)
        return f

    return decorate


def copy(src, dst, *keys):
    """Copy the values of the given field names from *src* to *dst*."""
    for key in keys:
        setattr(dst, key, getattr(src, key))
