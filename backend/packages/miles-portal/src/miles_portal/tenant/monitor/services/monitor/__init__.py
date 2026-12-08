"""监控 Service 聚合包。

对外::

    from miles_portal.tenant.monitor.services.monitor import MonitorService, alert_config_key
"""

from miles_portal.tenant.monitor.services.monitor.constants import alert_config_key
from miles_portal.tenant.monitor.services.monitor.service import MonitorService

__all__ = ["MonitorService", "alert_config_key"]
