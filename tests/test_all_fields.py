import tap_tester.connections as connections
import tap_tester.runner as runner
import tap_tester.menagerie as menagerie
from base import ActiveCampaignTest

class ActiveCampaignAllFields(ActiveCampaignTest):
    """Ensure running the tap with all streams and fields selected results in the replication of all fields."""

    MISSING_FIELDS = {
        "ecommerce_orders": {'order_products'},
        "contacts": {'email_empty'},
        "contact_lists": {'ip_4unsub', 'ip_4sub'},
        "users": {'password_updated_utc_timestamp', 'cdate', 'udate'},
        "conversion_triggers": {'automation_block'}
        }

    def name(self):
        return "activecampaign_all_fields"

    def test_run(self):
        """
        • Verify no unexpected streams were replicated
        • Verify that more than just the automatic fields are replicated for each stream.
        • verify all fields for each stream are replicated
        """

        # Streams to verify all fields tests
        expected_streams = self.expected_check_streams()

        # For `sms` stream it requires Professional plan of account. So, removing it from streams_to_test set.
        # BUG TDL-26417: Skip 'bounce_logs'
        # Streams that cannot have data generated
        streams_to_skip = {
            'addresses',
            'bounce_logs',
            'campaign_links',
            'contact_deals',
            'contact_emails',
            'deal_group_users',
            'deal_stages',
            'ecommerce_connections',
            'ecommerce_customers',
            'ecommerce_order_activities',
            'ecommerce_order_products',
            'ecommerce_orders',
            'email_activities',
            'goals',
            'site_messages',
            'sms',
            'templates',
            'webhooks',
        }

        expected_streams = expected_streams - streams_to_skip

        expected_automatic_fields = self.expected_automatic_fields()
        conn_id = connections.ensure_connection(self)

        found_catalogs = self.run_and_verify_check_mode(conn_id)
        expected_streams &= {catalog['stream_name'] for catalog in found_catalogs}

        # table and field selection
        test_catalogs_all_fields = [catalog for catalog in found_catalogs
                                    if catalog.get('tap_stream_id') in expected_streams]

        self.perform_and_verify_table_and_field_selection(
            conn_id, test_catalogs_all_fields)

        # grab metadata after performing table-and-field selection to set expectations
        # used for asserting all fields are replicated
        stream_to_all_catalog_fields = dict()
        for catalog in test_catalogs_all_fields:
            stream_id, stream_name = catalog['stream_id'], catalog['stream_name']
            catalog_entry = menagerie.get_annotated_schema(conn_id, stream_id)
            fields_from_field_level_md = [md_entry['breadcrumb'][1]
                                          for md_entry in catalog_entry['metadata']
                                          if md_entry['breadcrumb'] != []]
            stream_to_all_catalog_fields[stream_name] = set(
                fields_from_field_level_md)

        record_counts = self.run_and_verify_sync(conn_id)
        expected_streams = self.record_test_streams(expected_streams, record_counts)

        synced_records = runner.get_records_from_target_output()

        # Verify no unexpected streams were replicated
        synced_stream_names = set(synced_records.keys())
        self.assertSetEqual(expected_streams, synced_stream_names)


        for stream in expected_streams:
            with self.subTest(stream=stream):

                # expected values
                expected_all_keys = stream_to_all_catalog_fields[stream]
                expected_automatic_keys = expected_automatic_fields.get(
                    stream, set())

                # Verify that more than just the automatic fields are replicated for each stream.
                self.assertTrue(expected_automatic_keys.issubset(
                    expected_all_keys), msg='{} is not in "expected_all_keys"'.format(expected_automatic_keys-expected_all_keys))

                messages = synced_records.get(stream)
                # collect actual values
                actual_all_keys = set()
                for message in messages['messages']:
                    if message['action'] == 'upsert':
                        actual_all_keys.update(message['data'].keys())

                # As we can't generate following field by activecampaign APIs and UI, so removed it form expectation list.
                expected_all_keys = expected_all_keys - self.MISSING_FIELDS.get(stream, set())

                # verify all fields for each stream are replicated
                self.assertSetEqual(expected_all_keys, actual_all_keys)
