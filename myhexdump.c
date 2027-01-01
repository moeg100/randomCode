#include <stdio.h>

#include <string.h>
int main(){



  char a[256];
  int counter = 0;

  int offset = 0;

  unsigned int hex = 0;

  fgets(a, sizeof(a), stdin);

  //a[strcspn(a, "\n")] = '\0';

  printf("%08x ", hex);

  for(size_t i = 0; a[i] != '\0'; i++){
    if (counter == 16){
      printf("|%.16s|\n", a + offset);
      counter = 0;
      printf("%08x ", hex);
      offset += 16;
    }
    if (counter == 7){
      printf("\t");
    }

   
    printf("%02x ", (unsigned char)a[i]);

    counter++;
    ++hex;

    if (a[i] == '\n') {
      printf("\t   |");
      for (int j = 0; j < counter; j++) {
        unsigned char c = a[offset + j];
        printf("%c", (c >= 32 && c <= 126) ? c : '.');
      }
      printf("|");
    }


    /*
    if (a[i] == '\n'){
      printf("\t   |%.16s|", a + offset-1);
    
    }
    */

  
  }

  printf("\n%08x ", hex);
  //printf("\t |%.16s|\n", a + offset);



  //printf("Number is : %d\n In Hex : 0x%08X\n", (unsigned char) a, (unsigned char)a);
  return 0;
}
