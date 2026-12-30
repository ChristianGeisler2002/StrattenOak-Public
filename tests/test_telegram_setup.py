import unittest
from stratten_oak.telegram_setup import TelegramSetup


class TelegramSetupTests(unittest.TestCase):
    def configured(self):
        return TelegramSetup.from_mapping({'TELEGRAM_BOT_TOKEN':'123456:'+('x'*35),'TELEGRAM_USER_ID':'100','TELEGRAM_CHAT_ID':'200','SO_TELEGRAM_ENABLED':'true'})

    def test_empty_or_present_credentials_do_not_enable_transport(self):
        for setup in (TelegramSetup.from_mapping({}),self.configured()):self.assertFalse(setup.status()['enabled'])
        self.assertTrue(self.configured().status()['configured'])
        self.assertNotIn('x'*35,repr(self.configured()))

    def test_only_exact_owner_private_unforwarded_commands_are_accepted(self):
        setup=self.configured()
        message={'from':{'id':100},'chat':{'id':200,'type':'private'},'text':'/status'}
        self.assertTrue(setup.accept_owner_message({'message':message}))
        for change in ({'from':{'id':101}},{'chat':{'id':200,'type':'group'}},{'forward_origin':{}},
                       {'text':'run Python'},{'text':'/submit'},{'text':'/status '+('x'*500)}):
            self.assertFalse(setup.accept_owner_message({'message':message|change}))
        self.assertFalse(setup.accept_owner_message({'edited_message':message}))

    def test_non_numeric_ids_and_boolean_sender_do_not_authenticate(self):
        self.assertFalse(TelegramSetup.from_mapping({'TELEGRAM_USER_ID':'name'}).status()['configured'])
        setup=TelegramSetup('fixture',1,1)
        self.assertFalse(setup.accept_owner_message({'message':{'from':{'id':True},'chat':{'id':True,'type':'private'},'text':'/status'}}))
