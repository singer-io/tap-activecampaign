
import singer

from tap_activecampaign.streams import STREAMS, SUB_STREAMS, EMAIL_ACTIVITIES_PROGRESS, EmailActivities

LOGGER = singer.get_logger()

# Currently syncing sets the stream currently being delivered in the state.
# If the integration is interrupted, this state property is used to identify
#  the starting point to continue from.
# Reference: https://github.com/singer-io/singer-python/blob/master/singer/bookmarks.py#L41-L46
def update_currently_syncing(state, stream_name):
    if (stream_name is None) and ('currently_syncing' in state):
        del state['currently_syncing']
    else:
        singer.set_currently_syncing(state, stream_name)
    singer.write_state(state)


def sync(client, config, catalog, state):
    start_date = config.get('start_date')

    # Get selected_streams from catalog, based on state last_stream
    #   last_stream = Previous currently synced stream, if the load was interrupted
    last_stream = singer.get_currently_syncing(state)
    LOGGER.info('last/currently syncing stream: {}'.format(last_stream))
    selected_streams = []
    for stream in catalog.get_selected_streams(state):
        selected_streams.append(stream.stream)
    LOGGER.info('selected_streams: {}'.format(selected_streams))

    if 'email_activities' in selected_streams or EMAIL_ACTIVITIES_PROGRESS in state:
        EmailActivities._checkpoint_id(state)

    if EMAIL_ACTIVITIES_PROGRESS in state and (
            last_stream != 'email_activities' or 'email_activities' not in selected_streams):
        LOGGER.warning('Discarding stale email_activities checkpoint; the next sync will scan all contacts')
        del state[EMAIL_ACTIVITIES_PROGRESS]
        singer.write_state(state)

    if not selected_streams or selected_streams == []:
        return

    def sync_email_activities():
        LOGGER.info('START Syncing: email_activities')
        update_currently_syncing(state, 'email_activities')
        total_records = EmailActivities(client).sync_for_all_contacts(
            catalog, state, start_date, workers=config.get('email_activities_workers'))
        update_currently_syncing(state, None)
        LOGGER.info('FINISHED Syncing: email_activities, total_records: {}'.format(total_records))

    resume_email_activities = (
        last_stream == 'email_activities'
        and EMAIL_ACTIVITIES_PROGRESS in state and 'email_activities' in selected_streams)
    if resume_email_activities:
        sync_email_activities()

    # Loop through endpoints in selected_streams
    for stream_name in selected_streams:

        # parent stream will sync sub stream
        if stream_name in SUB_STREAMS.values():
            continue
        LOGGER.info('START Syncing: {}'.format(stream_name))
        
        stream_obj = STREAMS[stream_name](client)
        stream_obj.write_schema(catalog, stream_name)
        update_currently_syncing(state, stream_name)
        
        total_records = stream_obj.sync(
            client=client,
            catalog=catalog,
            state=state,
            start_date=start_date,
            path=stream_obj.path,
            selected_streams=selected_streams)

        update_currently_syncing(state, None)
        LOGGER.info('FINISHED Syncing: {}, total_records: {}'.format(
            stream_name,
            total_records))

    # email_activities is not synced by its parent stream: every contact is requested on each sync
    if 'email_activities' in selected_streams and not resume_email_activities:
        sync_email_activities()
