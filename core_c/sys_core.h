#ifndef SYS_CORE_H
#define SYS_CORE_H

#include <stdint.h>
#include <wchar.h>

#ifdef _WIN32
  #ifdef BUILDING_SYS_CORE
    #define SYS_API __declspec(dllexport)
  #else
    #define SYS_API __declspec(dllimport)
  #endif
#else
  #define SYS_API
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint64_t total_mb;
    uint64_t avail_mb;
    uint64_t used_mb;
    uint32_t memory_load_percent;
} RamStatus;

/* Citeste starea memoriei RAM prin GlobalMemoryStatusEx.
   Returneaza 0 la succes, -1 la eroare. */
SYS_API int get_ram_status(RamStatus *out_status);

/* Lanseaza un proces cu prioritate scazuta (BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW).
   Returneaza PID-ul (> 0) la succes sau 0 la eroare. */
SYS_API uint32_t launch_low_priority_process(const wchar_t *command_line);

/* Verifica daca un proces cu PID-ul specificat ruleaza in prezent.
   Returneaza 1 daca este activ, 0 daca nu ruleaza, -1 pentru PID invalid (0). */
SYS_API int is_pid_running(uint32_t pid);

/* Programeaza oprirea sistemului peste delay_seconds secunde.
   Returneaza 0 la succes sau codul de eroare Win32 (> 0) / -1 la esec. */
SYS_API int schedule_shutdown(uint32_t delay_seconds);

/* Anuleaza o oprire programata a sistemului.
   Returneaza 0 la succes sau codul de eroare Win32 (> 0) / -1 la esec. */
SYS_API int cancel_shutdown(void);

#ifdef __cplusplus
}
#endif

#endif /* SYS_CORE_H */
