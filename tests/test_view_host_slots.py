from nicegui import Client, ui


def test_new_view_keeps_existing_view_ids_and_order():
    from pixivvault_nicegui.ui.view_host import ViewHost

    client = Client(ui.page('/test-view-host'))
    try:
        with client, ViewHost() as host:
            first = ui.label('first')
            second = ui.label('second')
        before = host._to_dict()['slots']
        with host:
            third = ui.label('third')
        second.move(host, target_index=0)
        after = host._to_dict()['slots']
        assert list(after) == [f'view-{node.id}' for node in (second, first, third)]
        assert all(after[key] == data for key, data in before.items())
        assert after[f'view-{third.id}'] == {'ids': [third.id]}
        assert not host._to_dict().get('children')
    finally:
        client.delete()
