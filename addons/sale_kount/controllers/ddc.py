"""Device data collection (DDC) support endpoints for the storefront and portal.

The server issues one random session ID per Odoo browser session. The browser runs the Kount Web
Client SDK with that ID and reports when collection ended. Evaluate Order sends the ID only when
this browser session reported a completed collection for it; a missing or failed collection is
recorded on the evaluation and the ID is omitted rather than substituted.
"""
import uuid

from odoo import http
from odoo.http import request

from ..services.config import KountConfigError, get_config

SDK_URL = '/sale_kount/static/lib/kount-web-client-sdk.js'


class KountDeviceCollection(http.Controller):

    @http.route('/kount/ddc/config', type='jsonrpc', auth='public', methods=['POST'])
    def ddc_config(self):
        try:
            cfg = get_config(request.env, request.env['website'].get_current_website())
        except KountConfigError:
            return {'enabled': False}
        if not cfg.screening_ready:
            return {'enabled': False}
        session = request.session
        if not session.get('kount_ddc_session_id'):
            session['kount_ddc_session_id'] = uuid.uuid4().hex  # 32 chars, fresh per session
        sid = session['kount_ddc_session_id']
        return {
            'enabled': True,
            'clientId': cfg.client_id,
            'environment': cfg.ddc_environment,
            'sessionId': sid,
            'waitMs': cfg.ddc_wait_ms,
            'collected': session.get('kount_ddc_collected_sid') == sid,
            'sdkUrl': SDK_URL,
        }

    @http.route('/kount/ddc/collected', type='jsonrpc', auth='public', methods=['POST'])
    def ddc_collected(self, session_id=None, status=None):
        session = request.session
        sid = session.get('kount_ddc_session_id')
        if not sid or session_id != sid:
            return {'accepted': False}
        if status == 'collected':
            session['kount_ddc_collected_sid'] = sid
        else:
            session['kount_ddc_status'] = str(status or 'failed')[:32]
        return {'accepted': True}
