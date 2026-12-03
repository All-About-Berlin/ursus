from jinja2 import (
    Environment,
    FileSystemLoader,
    nodes,
    pass_context,
    select_autoescape,
    StrictUndefined,
)
from jinja2.ext import Extension
from jinja2.meta import find_referenced_templates
from jinja2_simple_tags import StandaloneTag, ContainerTag
from markdown.serializers import to_html_string
from markupsafe import Markup
from ordered_set import OrderedSet
from pathlib import Path
from rcssmin import cssmin
from rjsmin import jsmin
from typing import Generator
from ursus.config import config
from ursus.context_processors import Context, EntryURI
from ursus.renderers import Renderer
from ursus.utils import get_files_in_path, make_picture_element, is_ignored_file
import logging
import sass


logger = logging.getLogger(__name__)


class FragmentLoaderExtension(Extension):
    """
    Base class for {% tag %}/{% allTag %} queue-and-render extensions.

    Subclasses define `tags`, `render_tag`, and `fragments_attr`, and override
    `should_minify()` and `minify()`.
    """

    render_tag: str
    fragments_attr: str

    def __init__(self, environment):
        super().__init__(environment)
        environment.extend(**{self.fragments_attr: OrderedSet([])})

    def parse(self, parser):
        token = next(parser.stream)

        if token.test(f"name:{self.render_tag}"):
            call = self.call_method("_render", args=[nodes.ContextReference()])
            return nodes.Output([nodes.MarkSafe(call)]).set_lineno(token.lineno)
        else:
            body = parser.parse_statements([f"name:end{token.value}"], drop_needle=True)
            return nodes.CallBlock(self.call_method("_queue"), [], [], body).set_lineno(token.lineno)

    def should_minify(self) -> bool:
        return False

    def minify(self, code: str) -> str:
        return code

    def _render(self, caller):
        fragments = getattr(self.environment, self.fragments_attr)
        output = "\n".join(fragments)
        if self.should_minify():
            output = self.minify(output)
        fragments.clear()
        return Markup(output)

    def _queue(self, caller):
        getattr(self.environment, self.fragments_attr).add(caller())
        return ""


class JsLoaderExtension(FragmentLoaderExtension):
    """
    Jinja extension. Adds the {% js %}, {% queueJs %}, and {% alljs %} tags.

    All javascript code between {% js %} or {% queueJs %} tags is combined and
    queued for future output. It's minified if config.minify_js is True.

    {% alljs %} outputs the queued javascript code. The code is included in
    order of addition. If the same code is queued multiple times, it's only
    output once.
    """

    tags = {"js", "queueJs", "alljs"}
    render_tag = "alljs"
    fragments_attr = "js_fragments"

    def should_minify(self) -> bool:
        return config.minify_js

    def minify(self, code: str) -> str:
        return str(jsmin(code))


class CssLoaderExtension(FragmentLoaderExtension):
    """
    Jinja extension. Adds the {% css %}, {% queueCss %}, and {% allCss %} tags.

    All CSS code between {% css %} or {% queueCss %} tags is combined and
    queued for future output. It's minified if config.minify_css is True.

    {% allCss %} outputs the queued CSS code. The code is included in
    order of addition. If the same code is queued multiple times, it's only
    output once.
    """

    tags = {"css", "queueCss", "allCss"}
    render_tag = "allCss"
    fragments_attr = "css_fragments"

    def should_minify(self) -> bool:
        return config.minify_css

    def minify(self, code: str) -> str:
        return str(cssmin(code))


class ScssLoaderExtension(ContainerTag):
    """
    Jinja extension. Adds the {% scss %} tag.

    All Sass code in {% scss %} tags is converted to CSS.
    It's also minified if config.minify_css is True.
    """

    tags = {"scss"}
    safe_output = True

    def __init__(self, *args, **kwargs):
        self.scss_cache = {}

    def render(self, caller):
        scss_code = caller()
        if scss_code not in self.scss_cache:
            self.scss_cache[scss_code] = Markup(
                sass.compile(
                    string=scss_code,
                    output_style="compressed" if config.minify_css else "nested",
                    include_paths=[str(config.templates_path)],
                )
            )
        return self.scss_cache[scss_code]


class ResponsiveImageExtension(StandaloneTag):
    """Jinja extension. Adds {% image %} tag.

    Usage: {% image 'relative/path/to/original.jpg' img_class='a_css_class' sizes='(min-width: 600px) 160px, 320px' %}

    This tag is replaced by a responsive <picture> element. The correct image transforms for the given source image are
    used.
    """

    tags = {"image"}
    safe_output = True

    def render(self, image_entry_uri, css_class=None, alt=None, sizes=None):
        img_attrs = {}

        if css_class:
            img_attrs["class"] = css_class
        if alt:
            img_attrs["alt"] = alt

        # Render the same way as Python Markdown does, for consistency
        return to_html_string(make_picture_element(self.context, image_entry_uri, img_attrs, sizes))


@pass_context
def render_filter(context, value) -> str:
    return context.eval_ctx.environment.from_string(value).render(**context)


class JinjaRenderer(Renderer):
    """
    Renders all .jinja templates in the templates directory, unless their name starts with '_'.
    """

    def __init__(self):
        super().__init__()

        self.template_environment = Environment(
            loader=FileSystemLoader(config.templates_path),
            extensions=config.jinja_extensions,
            autoescape=select_autoescape(),
            undefined=StrictUndefined,
        )

        self.template_environment.filters["render"] = render_filter
        self.template_environment.filters.update(config.jinja_filters)

        self._direct_child_templates_cache = {}

    def get_child_templates(self, template_path: Path, changed_templates: set[Path]) -> set[Path]:
        dependencies = set()

        # Parsing all the templates is slow, so we cache the list of child templates unless
        # that template has changed.

        if template_path in changed_templates:
            self._direct_child_templates_cache.pop(template_path, None)

        if template_path not in self._direct_child_templates_cache:
            with (config.templates_path / template_path).open() as template_file:
                ast = self.template_environment.parse(template_file.read())
            self._direct_child_templates_cache[template_path] = set(
                [Path(t.removeprefix("/")) for t in find_referenced_templates(ast)]
            )

        child_template_paths = self._direct_child_templates_cache[template_path]

        for child_template_path in child_template_paths:
            dependencies.add(child_template_path)
            dependencies.update(self.get_child_templates(child_template_path, changed_templates))
        return dependencies

    def is_entry_template(self, template_path: Path) -> bool:
        return template_path.with_suffix("").stem == "entry"

    def template_can_render_entry(self, template_path: Path, context: Context, entry_uri: EntryURI) -> bool:
        entry_path = Path(entry_uri)
        if entry_path.parent != template_path.parent:
            return False

        is_dedicated_template_for_this_entry = template_path.with_suffix("").stem == entry_path.stem
        if is_dedicated_template_for_this_entry:
            return True

        template_suffixes = "".join([template_path.with_suffix("").suffix, template_path.suffix])
        entry_has_dedicated_template = (
            config.templates_path / template_path.parent / (entry_path.stem + template_suffixes)
        ).exists()
        if self.is_entry_template(template_path) and not entry_has_dedicated_template:
            return True

        return False

    def render_template(self, template_path: Path, context: Context, output_path: Path) -> Generator[Path, None, None]:
        """Returns an entry into a template, and saves it under output_path
        Args:
            template_path (Path): Path to the template to use, relative to output_path.
            context (dict): Context object used to render the template.
            output_path (str): Path of the generated file, relative to the output_path.
        """
        logger.info("Rendering %s", str(output_path))
        abs_output_path = config.output_path / output_path
        abs_output_path.parent.mkdir(parents=True, exist_ok=True)
        template = self.template_environment.get_template(str(template_path))
        template.stream(**context).dump(str(abs_output_path))
        yield output_path

    def get_template_paths(self) -> list[Path]:
        return get_files_in_path(config.templates_path, suffix=".jinja")

    def get_entry_output_path(self, template_path: Path, entry_uri: EntryURI) -> Path:
        """Gets the path where the rendered template will be saved
        Args:
            template_path (Path): Template used to render the entry
            entry_uri (str): URI of the entry to render
        Returns:
            Path: Rendered template output path, relative to the output_path.
        """
        output_suffix = template_path.with_suffix("").suffix  # Remove .jinja, so that .html.jinja becomes .html
        return Path(entry_uri).with_suffix(output_suffix)

    def render_entry(self, template_path: Path, context: Context, entry_uri: EntryURI) -> Generator[Path, None, None]:
        """Returns an entry into a template, and saves it under output_path
        Args:
            template_path (Path): Path to the template to use, relative to output_path.
            context (dict): Context object used to render the template.
            entry_uri (str): URI of the entry to render
        Returns:
            Path: Path of the generated file, relative to the output_path.
        """
        specific_context = {
            **context,
            "entry": context["entries"][entry_uri],
            "entry_uri": entry_uri,
        }
        output_path = self.get_entry_output_path(template_path, entry_uri)
        yield from self.render_template(template_path, specific_context, output_path)

    def render(self, context: Context, changed_files: set[Path] | None = None) -> set[Path]:
        template_paths = self.get_template_paths()

        render_queue: OrderedSet = OrderedSet([])
        files_to_keep: set[Path] = set()

        changed_entry_uris = set()
        changed_templates = set()

        for file in changed_files or set():
            if not (file.exists() and file.is_file()):
                continue

            if file.is_relative_to(config.content_path) and not is_ignored_file(file, config.content_path):
                changed_entry_uris.add(EntryURI(str(file.relative_to(config.content_path))))
            elif file.is_relative_to(config.templates_path):
                changed_templates.add(file.relative_to(config.templates_path))
            else:
                continue

        if changed_templates and config.fast_rebuilds:
            # Also rerender templates that depend on the changed templates (for example style.css > layout.html > index.html)
            changed_parent_templates = set()
            for template_path in template_paths:
                dependencies = self.get_child_templates(template_path, changed_templates)
                for changed_template in changed_templates:
                    if changed_template in dependencies:
                        logger.info(f"{template_path} is affected by {changed_template} change")
                        changed_parent_templates.add(template_path)
            changed_templates.update(changed_parent_templates)

        # Process edited entries
        for entry_uri in changed_entry_uris:
            for template_path in template_paths:
                if self.template_can_render_entry(template_path, context, entry_uri):
                    render_queue.add(("entry", template_path, entry_uri))

        # Process edited templates
        for template_path in changed_templates:
            if template_path.suffix != ".jinja" or is_ignored_file(
                config.templates_path / template_path, config.templates_path
            ):
                continue

            can_render_an_entry = False
            for entry_uri in context["entries"]:
                if self.template_can_render_entry(template_path, context, entry_uri):
                    render_queue.add(("entry", template_path, entry_uri))
                    can_render_an_entry = True

            if not self.is_entry_template(template_path) and not can_render_an_entry:
                render_queue.add(("template", template_path, template_path.with_suffix("")))

        # Process everything else
        for template_path in template_paths:
            can_render_an_entry = False
            for entry_uri in context["entries"]:
                if self.template_can_render_entry(template_path, context, entry_uri):
                    can_render_an_entry = True
                    if config.fast_rebuilds:
                        files_to_keep.add(self.get_entry_output_path(template_path, entry_uri))
                    else:
                        render_queue.add(("entry", template_path, entry_uri))

            if not self.is_entry_template(template_path) and not can_render_an_entry:
                output_path = template_path.with_suffix("")  # Remove .jinja
                if config.fast_rebuilds:
                    files_to_keep.add(output_path)
                else:
                    render_queue.add(("template", template_path, output_path))

        for render_type, template_path, value in render_queue:
            if render_type == "entry":
                files_to_keep.update(self.render_entry(template_path, context, value))
            elif render_type == "template":
                files_to_keep.update(self.render_template(template_path, context, value))

        return files_to_keep
