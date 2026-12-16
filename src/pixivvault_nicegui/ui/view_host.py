"""Keep each direct child of the shell's content column in its own Vue slot."""
from nicegui import ui


class ViewHost(ui.element, component='view_host.js', default_classes='nicegui-column'):
    def _to_dict(self):
        data = super()._to_dict()
        children = data.pop('children', ())
        data['slots'] = {f'view-{child}': {'ids': [child]} for child in children}
        data['props'] = dict(data.get('props', {}), view_order=children)
        return data
