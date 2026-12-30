"""Credential-free Telegram setup contract. No transport/send is activated."""
from dataclasses import dataclass,field
import re


@dataclass(frozen=True)
class TelegramSetup:
    token:str=field(default='',repr=False)
    user_id:int|None=None
    chat_id:int|None=None
    requested:bool=False

    @classmethod
    def from_mapping(cls,values):
        token=values.get('TELEGRAM_BOT_TOKEN','')
        def numeric(key):
            value=values.get(key,'')
            if not isinstance(value,str) or not 1<=len(value)<=19 or not value.isascii() or not value.isdigit():return None
            result=int(value)
            return result if 0<result<2**63 else None
        valid=isinstance(token,str) and bool(re.fullmatch(r'[0-9]{5,15}:[A-Za-z0-9_-]{30,80}',token))
        return cls(token if valid else '',numeric('TELEGRAM_USER_ID'),numeric('TELEGRAM_CHAT_ID'),values.get('SO_TELEGRAM_ENABLED')=='true')

    def status(self):
        return {'configured':bool(self.token and self.user_id and self.chat_id),'enabled':False,
                'reason':'RELEASE_GATES_AND_EXPLICIT_CHANNEL_ACTIVATION_REQUIRED',
                'supported_future_commands':['/status','/A1','/A2','/A3','/A4','/pause','/help']}

    def accept_owner_message(self,update):
        if type(update) is not dict or 'edited_message' in update:return False
        message=update.get('message')
        if type(message) is not dict or any(key in message for key in ('forward_origin','forward_from','forward_date')):return False
        sender,chat=message.get('from'),message.get('chat')
        if type(sender) is not dict or type(chat) is not dict:return False
        if (type(sender.get('id')) is not int or type(chat.get('id')) is not int or sender.get('id')!=self.user_id
                or chat.get('id')!=self.chat_id or chat.get('type')!='private'):return False
        body=message.get('text')
        return type(body) is str and body in self.status()['supported_future_commands'] and bool(self.token)
