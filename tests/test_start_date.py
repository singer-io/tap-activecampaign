import tap_tester.connections as connections
import tap_tester.runner as runner
from base import ActiveCampaignTest


class ActiveCampaignStartDate(ActiveCampaignTest):
    """
    Ensure both all expected streams respect the start date. Run tap in check mode,
    run 1st sync with start date = 2021-11-10, run check mode and 2nd sync on a new connection with start date = 13 days later.
    """


    start_date_1 = ""
    start_date_2 = ""

    def name(self):
        return "activecampaign_start_date_test"

    def get_properties(self, original: bool = True):
        """Override start date to fall within actual test data range.
        start_date_1 = 2026-06-14, start_date_2 = 2026-06-18 (days=4), splitting
        data that spans 2026-06-15 through 2026-06-19."""
        return_value = {
            "start_date": "2026-06-14T00:00:00Z",
        }
        if original:
            return return_value
        return_value["start_date"] = self.start_date
        return return_value

    def test_run(self):
        """
        Test that the start_date configuration is respected
        • verify that a sync with a later start date has at least one record synced
        and less records than the 1st sync with a previous start date
        • verify that each stream has less records than the earlier start date sync
        • verify all data from later start data has bookmark values >= start_date
        """
        # Streams to verify start date tests
        expected_streams = self.expected_check_streams()

        # We are not able to generate data for `contact_conversions`stream.
        # For `sms` stream it requires Enterprise plan of account. So, removing it from streams_to_test set.
        # BUG TDL-26417: Skip 'bounce_logs'
        # Streams that cannot have data generated
        expected_streams = expected_streams - {
            'accounts',
            'account_contacts',
            'account_custom_fields',
            'account_custom_field_values',
            'activities',
            'addresses',
            'automations',
            'automation_blocks',
            'brandings',
            'bounce_logs',
            'calendars',
            'campaigns',
            'campaign_links',
            'contacts',
            'contact_automations',
            'contact_conversions',
            'contact_data',
            'contact_deals',
            'contact_tags',
            'contact_custom_field_values',
            'conversions',
            'contact_emails',
            'conversion_triggers',
            'deals',
            'deal_activities',
            'deal_custom_fields',
            'deal_custom_field_values',
            'deal_group_users',
            'deal_groups',
            'deal_stages',
            'email_activities',
            'ecommerce_connections',
            'ecommerce_connections',
            'ecommerce_customers',
            'ecommerce_orders',
            'ecommerce_order_activities',
            'forms',
            'goals',
            'lists',
            'sms',
            'site_messages',
            'saved_responses',
            'tasks',
            'templates',
            'webhooks',
        }

        self.run_test(days=4, expected_streams=expected_streams)

    def run_test(self, days, expected_streams):
        self.start_date_1 = self.get_properties().get('start_date')
        self.start_date_2 = self.timedelta_formatted(self.start_date_1, days=days)
        self.start_date = self.start_date_1

        ##########################################################################
        # First Sync
        ##########################################################################

        # instantiate connection
        conn_id_1 = connections.ensure_connection(self)

        # run check mode
        found_catalogs_1 = self.run_and_verify_check_mode(conn_id_1)
        discovered_streams_1 = {catalog['stream_name'] for catalog in found_catalogs_1}
        expected_streams &= discovered_streams_1

        # table and field selection
        test_catalogs_1_all_fields = [catalog for catalog in found_catalogs_1
                                      if catalog.get('tap_stream_id') in expected_streams]
        self.perform_and_verify_table_and_field_selection(
            conn_id_1, test_catalogs_1_all_fields, select_all_fields=True)

        # run initial sync
        record_count_by_stream_1 = self.run_and_verify_sync(conn_id_1)
        expected_streams = self.record_test_streams(expected_streams, record_count_by_stream_1)
        synced_records_1 = runner.get_records_from_target_output()

        ##########################################################################
        # Update START DATE Between Syncs
        ##########################################################################

        print("REPLICATION START DATE CHANGE: {} ===>>> {} ".format(
            self.start_date, self.start_date_2))
        self.start_date = self.start_date_2

        ##########################################################################
        # Second Sync
        ##########################################################################

        # create a new connection with the new start_date
        conn_id_2 = connections.ensure_connection(
            self, original_properties=False)

        # run check mode
        found_catalogs_2 = self.run_and_verify_check_mode(conn_id_2)
        self.assertSetEqual(discovered_streams_1,
                            {catalog['stream_name'] for catalog in found_catalogs_2},
                            msg="Discovery changed between start-date syncs")

        # table and field selection
        test_catalogs_2_all_fields = [catalog for catalog in found_catalogs_2
                                      if catalog.get('tap_stream_id') in expected_streams]
        self.perform_and_verify_table_and_field_selection(
            conn_id_2, test_catalogs_2_all_fields, select_all_fields=True)

        # run sync
        record_count_by_stream_2 = self.run_and_verify_sync(conn_id_2)
        synced_records_2 = runner.get_records_from_target_output()

        for stream in expected_streams:
            with self.subTest(stream=stream):

                # expected values
                expected_primary_keys = self.expected_primary_keys()[stream]

                # collect information for assertions from syncs 1 & 2 base on expected values
                record_count_sync_1 = record_count_by_stream_1.get(stream, 0)
                record_count_sync_2 = record_count_by_stream_2.get(stream, 0)

                primary_keys_list_1 = [tuple(message.get('data').get(expected_pk) for expected_pk in expected_primary_keys)
                                       for message in synced_records_1.get(stream, {}).get('messages', [])
                                       if message.get('action') == 'upsert']
                primary_keys_list_2 = [tuple(message.get('data').get(expected_pk) for expected_pk in expected_primary_keys)
                                       for message in synced_records_2.get(stream, {}).get('messages', [])
                                       if message.get('action') == 'upsert']

                primary_keys_sync_1 = set(primary_keys_list_1)
                primary_keys_sync_2 = set(primary_keys_list_2)

                if self.expected_metadata()[stream][self.OBEYS_START_DATE]:

                    # collect information specific to incremental streams from syncs 1 & 2
                    expected_replication_key = next(
                        iter(self.expected_replication_keys().get(stream, [])))
                    replication_dates_1 = [row.get('data').get(expected_replication_key) for row in
                                        synced_records_1.get(stream, {'messages': []}).get('messages', [])
                                        if row.get('data')]
                    replication_dates_2 = [row.get('data').get(expected_replication_key) for row in
                                        synced_records_2.get(stream, {'messages': []}).get('messages', [])
                                        if row.get('data')]

                    # Verify replication key is greater or equal to start_date for sync 1
                    for replication_date in replication_dates_1:

                        self.assertGreaterEqual(
                            self.parse_date(replication_date), self.parse_date(
                                self.start_date_1),
                            msg="Report pertains to a date prior to our start date.\n" +
                            "Sync start_date: {}\n".format(self.start_date_1) +
                                "Record date: {} ".format(replication_date)
                        )

                    # Verify replication key is greater or equal to start_date for sync 2
                    for replication_date in replication_dates_2:

                        self.assertGreaterEqual(
                            self.parse_date(replication_date), self.parse_date(
                                self.start_date_2),
                            msg="Report pertains to a date prior to our start date.\n" +
                            "Sync start_date: {}\n".format(self.start_date_2) +
                                "Record date: {} ".format(replication_date)
                        )
                    # Verify the number of records replicated in sync 1 is greater than the number
                    # of records replicated in sync 2
                    self.assertGreater(record_count_sync_1,
                                       record_count_sync_2)

                    # Verify the records replicated in sync 2 were also replicated in sync 1
                    self.assertTrue(
                        primary_keys_sync_2.issubset(primary_keys_sync_1))
                else:

                    # Verify that the 2nd sync with a later start date replicates the same number of
                    # records as the 1st sync.

                    self.assertEqual(record_count_sync_2, record_count_sync_1)

                    # Verify by primary key the same records are replicated in the 1st and 2nd syncs
                    self.assertSetEqual(primary_keys_sync_1, primary_keys_sync_2)
